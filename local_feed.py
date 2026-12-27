"""A small read-only live feed for the person spotting beside the meter (LOCAL_FEED_PORT in main.py; off unless set).

The database path adds 15+ seconds: an event is only sent after it ends, then it is uploaded, then the spotter page polls for it.
This serves the same numbers over the home network straight from the running meter:

    GET /live          JSON: the latest one-second reading, the event in progress (if any), the recent closed events, and the
                       recent "near misses" (loud passes the rules did not count; main.py is_near_miss)
    GET /  or /spotter.html    the spotter page (spotter.html next to this file), so it can read /live from the same address

It stores nothing and sends nothing to the database. Only addresses on a private network (home Wi-Fi, loopback) are answered, so
a port forwarded by mistake still shows nothing to the internet. No login: the numbers are the ones the public site already shows.
Standard library only; if the port cannot be opened the meter carries on without it.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("local_feed")

MAX_EVENTS = 200   # closed events kept in memory (about as many as a long session sees)


class LocalFeed:
    """What the meter's sensor loop and event workers last said, kept in memory for /live. Thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: dict | None = None
        self._open: dict | None = None
        self._events: deque = deque(maxlen=MAX_EVENTS)
        self._near: deque = deque(maxlen=MAX_EVENTS)
        self._seq = 0
        self._near_seq = 0

    def set_reading(self, ts: str, dba: float, dbc: float, cls: str | None) -> None:
        with self._lock:
            self._latest = {"ts": ts, "dba": round(dba, 1), "dbc": round(dbc, 1), "cls": cls}

    def set_open(self, since_epoch: float | None, cls: str | None = None, dba: float | None = None, dbc: float | None = None) -> None:
        """The event in progress (since_epoch is its first second), or None when no event is open."""
        with self._lock:
            self._open = None if since_epoch is None else {"since": round(since_epoch, 3), "cls": cls, "dba": dba, "dbc": dbc}

    def add_event(self, ts: str, dba: float, dbc: float, cls: str, duration: float | None = None) -> None:
        """A closed event, as soon as it closes. `ts` is the same timestamp the database row gets, so a page can tell them apart."""
        with self._lock:
            self._seq += 1
            self._events.append({"seq": self._seq, "ts": ts, "dba": round(dba, 2), "dbc": round(dbc, 2), "cls": cls,
                                 "duration": duration, "siren": False})

    def add_near_miss(self, ts: str, dba: float, dbc: float) -> None:
        """A pass that closed without being counted but was loud in the bass (main.py is_near_miss). `ts` is the pass's loudest second;
        dba is the dBA read at the same moment as dbc, so dbc minus dba is its bass gap."""
        with self._lock:
            self._near_seq += 1
            self._near.append({"seq": self._near_seq, "ts": ts, "dba": round(dba, 2), "dbc": round(dbc, 2)})

    def mark_siren(self, ts: str) -> None:
        """The siren check (a few seconds later) found this event was a siren."""
        with self._lock:
            for e in self._events:
                if e["ts"] == ts:
                    e["siren"] = True

    def snapshot(self, station: str | None) -> dict:
        with self._lock:
            return {"station": station, "now_ms": int(time.time() * 1000), "latest": self._latest, "open": self._open,
                    "events": [dict(e) for e in self._events], "near_misses": [dict(e) for e in self._near]}


def private_address(addr: str) -> bool:
    """True for a home-network, link-local or loopback address."""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_private or ip.is_loopback or ip.is_link_local


def make_handler(feed: LocalFeed, station_fn, page_path: Path):
    class Handler(BaseHTTPRequestHandler):
        server_version = "mhnp-meter"
        protocol_version = "HTTP/1.0"

        def log_message(self, *args) -> None:   # no per-request lines in the service log
            pass

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if not private_address(self.client_address[0]):
                return self._send(403, b"home network only\n", "text/plain; charset=utf-8")
            path = self.path.split("?", 1)[0]
            if path == "/live":
                body = json.dumps(feed.snapshot(station_fn()), separators=(",", ":")).encode()
                return self._send(200, body, "application/json")
            if path in ("/", "/spotter.html"):
                try:
                    return self._send(200, page_path.read_bytes(), "text/html; charset=utf-8")
                except OSError:
                    return self._send(404, b"spotter.html not found next to local_feed.py\n", "text/plain; charset=utf-8")
            self._send(404, b"not found\n", "text/plain; charset=utf-8")

    return Handler


def start(feed: LocalFeed, port: int, station_fn, page_path: Path | str, bind: str = "0.0.0.0") -> bool:
    """Serve in a background thread. Returns False (and logs why) if the port could not be opened."""
    try:
        server = ThreadingHTTPServer((bind, port), make_handler(feed, station_fn, Path(page_path)))
    except OSError as exc:
        log.warning("Local feed not started: cannot listen on %s:%s (%s). The meter carries on without it.", bind, port, exc)
        return False
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="local-feed", daemon=True).start()
    log.info("Local feed on port %s (home network only): /live and the spotter page", port)
    return True
