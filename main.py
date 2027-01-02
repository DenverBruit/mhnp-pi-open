#!/usr/bin/env python3
"""Noise monitor node (Raspberry Pi + PCB Artists I2C sound level sensor).

Pipeline
    sensor thread  -> samples LAeq/LCeq (fast) 4x/second, keeps the peak of each 1 s window
                   -> SQLite (the event is saved first) -> exceedance_queue -> exceedance worker (siren check, label, Supabase)
                   -> heartbeat readings every HEARTBEAT_SECONDS -> push queue -> Supabase
    resync thread  -> re-sends exceedances that never reached Supabase
    device thread  -> learns this Pi's station from its DEVICE_TOKEN (device_station), sends the alive message + health (device_seen)
    report thread  -> picks up 'pending' rows in pending_reports for THIS station, files Denver 311 (only if FILE_311 is on)

The 311 filer Pi (ROLE=filer) runs none of the above except the device and report threads: it files the queued 311 reports for
EVERY station, with each station's numbers taken from the database (report_filer.sql). Meters set FILE_311=0 and only measure.

Environment (systemd unit or .env next to this file)
    SUPABASE_URL, SUPABASE_KEY     required for cloud sync. SUPABASE_KEY is the PUBLIC (publishable) key, not the secret key.
    DEVICE_TOKEN                   required for cloud sync: this Pi's own login, made in the SQL editor with
                                   select public.issue_device_token('<serial>', '<station id>');   (device_auth.sql)
                                   The database decides the station from the token; the Pi cannot write to any other station.
    STATION_ID                     optional: skip the devices lookup (development; uploads still go to the token's station)
    STATION_TZ                     default America/Denver (defines "today" for counts and reports)
    I2C_BUS / I2C_ADDRESS          sound sensor location, default 1 and 0x48 (see `sudo i2cdetect -y 1`)
    DECIBEL_THRESHOLD              default 85.0 (dBA), as heard 50 ft from the lane. A monitor at another distance moves it (Distance)
    AUDIO_CAPTURE                  1 = also save numbers describing each event's sound, to train a better vehicle classifier (default 0, off).
                                   Never the audio itself. See audio_samples.sql; turn it off again when you have enough.
    AUDIO_CAPTURE_MAX              most samples to keep in the local file (default 2000)
    AUDIO_PASS_CAPTURE             1 = research: for EVERY pass (not just events) keep numbers describing the sound at the pass's loudest
                                   dBC moment, in a local file only (pass_sound.jsonl, never uploaded): a 2 Hz spectrum from 20 to 250 Hz, the strongest
                                   low line every 0.5 s, low/mid/high level tracks, and how fast and how strongly the loudness pulses (2-125 Hz). Numbers only, never the audio, and none of the sound-model
                                   numbers that AUDIO_CAPTURE keeps. Default 0, off. Needs the sound model files, as the siren check does.
    AUDIO_PASS_CAPTURE_MAX         most passes to keep in that file (default 3000); AUDIO_PASS_CAPTURE_FILE moves it
    LF_DELTA_THRESHOLD             default 15.0 (dB): low-frequency (LF) event when dBC - dBA is greater than this
    LF_FLOOR_DB                    default = DECIBEL_THRESHOLD: ...and dBA or dBC must be at least this
    EVENT_MODE                     'episode' (default): one record per noise event, up to EPISODE_MAX_SECONDS (a longer sound becomes consecutive
                                   events, one record each). 'cooldown': the earlier
                                   behaviour (the first loud second, then at most one more every ALERT_COOLDOWN_SECONDS). Set
                                   EVENT_MODE=cooldown in .env to go back.
    EPISODE_DROP_DB / EPISODE_RISE_DB   default 6 / 6: a fall of this many dB below an event's peak, followed by a rise this many dB above
                                   the low point, starts a NEW event (two vehicles, not one long sound)
    EPISODE_QUIET_SECONDS          default 3: an event ends after this many seconds below the limits
    EPISODE_HYSTERESIS_DB          default 5: the limits are lowered by this much while an event is open, so a dip just under them
                                   does not end it
    EPISODE_MAX_SECONDS            default 30: a longer sound is recorded as consecutive events of at most this length
    MINUTE_SUMMARIES               default 1 (on): every minute, summarize EVERY quarter-second reading (LAeq/LCeq, max, L10/L50/L90,
                                   seconds over the limits, 1-dB histograms) for research use. Kept in SQLite, uploaded in batches.
                                   Each row also carries the unweighted level (dBZ: LZeq, max, L10/L50/L90), read in the same
                                   I2C read as dBA and dBC. dBZ is research-only: it never decides an event, a pass or a count.
    MINUTE_UPLOAD_SECONDS          default 300: how often the batches of minute summaries are uploaded (one request each time).
    PASS_LOG                       default 1 (on): also record every vehicle pass at or above PASS_FLOOR_DBA or PASS_FLOOR_DBC, the loud
                                   events AND the ones just under the event rules, for research (what a given dBA or dBC limit would
                                   catch). Separate from events: never counted on the site, never in a 311 report, no audio model run.
                                   Kept in SQLite and uploaded in batches (noise_passes, passes.sql), like the minute summaries.
                                   Each pass also records its highest dBZ reading and its dBZ sound exposure (max_dbz, lze; dbz.sql).
    OCT_BANDS                      default 1 (on, automatic): acts only when the sensor's VERSION register says Oct (0xAD), so a legacy
                                   sensor ignores it and a swapped sensor needs no .env change; set 0 to switch it off. On an Oct
                                   sensor: set the sensor's averaging time to 125 ms and record the 27 third-octave band levels
                                   (20 Hz to 8 kHz, unweighted dB SPL) of the reading where each pass peaked in dBA and of the one where it peaked in dBC (bands_at_max_dba, bands_at_max_dbc;
                                   oct_bands.sql must be run in Supabase first, or the bands are dropped on upload). Ignored on a
                                   legacy sensor. Band levels get no dBA/dBC calibration offset: check them against a reference first.
    OCT_SERIES                     default 0 (off). Needs OCT_BANDS on (the default). Also keep EVERY band reading of each pass that counts as an
                                   EVENT (one per quarter second while the sound is loud enough to read bands), not just the two peak ones,
                                   so the spectrum can be followed through the pass (bands_series, stored in noise_pass_series;
                                   oct_band_series.sql must be run in Supabase first, or the series is dropped on upload). About 3 KB
                                   per event. Passes that are not events keep their two peak band sets only. Set OCT_SERIES=all to keep
                                   the series of every pass (about 3 KB each, and most passes are not events: it can fill the database).
    OCT_PULSE                      default 0 (off). Needs OCT_BANDS on (an Oct sensor). While a pass is loud, read the 40-200 Hz bands about 40
                                   times a second and store the pulse numbers of the pass: pulse_hz (strongest rate of beating, 2 to 16 a
                                   second), pulse_db (its swing), pulse_share (how regular, 0 to 1), pulse_s and pulse_spec (57 swings,
                                   the whole beating spectrum). pass_pulse.sql must be run in Supabase first, or they are dropped on upload.
                                   Sets the sensor's averaging time to OCT_PULSE_TAVG_MS (default 31, allowed 16 to 125) instead of 125 ms:
                                   this also changes the 27 band levels, and dBA/dBC may differ from a 125 ms meter (the Oct's fast dBA/dBC
                                   registers may follow it), so use it on a research meter only. Only the loudest 4 seconds of each pass are kept as raw readings
                                   (pulse_peak: times and levels, about 1 KB; pass_pulse_peak.sql must be run first), so any measure can be worked out later.
    PASS_FLOOR_DBA / PASS_FLOOR_DBC   default 75 / 85: a pass is logged once dBA or dBC reaches this. Same rules as events otherwise
                                   (EPISODE_* settings: one record per sound, a new record when a second vehicle comes along).
    PASS_FLOOR_NIGHT_DBA / PASS_FLOOR_NIGHT_DBC   default unset (off). A lower pass floor for the night hours only, e.g.
                                   PASS_FLOOR_NIGHT_DBA=62 records the ordinary traffic overnight, when most passes are a single vehicle,
                                   and leaves the day floors alone (a low floor by day merges several vehicles into one pass). Unset
                                   one of the two and that scale keeps its day floor. Used as set: not moved by the distance adjustment.
                                   Only passes: events and counts do not change. The log's startup line says the night floors.
    PASS_NIGHT_START_HOUR / PASS_NIGHT_END_HOUR   default 22 / 6: the night hours, 24-hour clock, local time (STATION_TZ). No restart is
                                   needed when the floor changes at 22:00 or 06:00: it is decided for every second.
    EVENT_BASELINE_SECONDS         default 10: each event also records the median dBA and dBC of the quiet seconds just before it
                                   (base_dba / base_dbc), so dBA - base_dba shows whether dBA rose with the event. A passing
                                   vehicle raises dBA at least a little; wind on the microphone mostly raises dBC alone.
    ALERT_COOLDOWN_SECONDS         default 5 (cooldown mode only)
    HEARTBEAT_SECONDS              default 15: how often a routine reading is sent while it is quiet (events are sent as soon as they end).
                                   Each upload is one request that counts toward the database's egress, so this is the biggest dial.
    LOCAL_FEED_PORT                default 0 (off). e.g. 8080: serve a live feed and the spotter page over the home network
                                   (local_feed.py), so a person spotting beside the meter sees events the moment they close
                                   instead of 15+ seconds later through the database. Read-only; stores and uploads nothing;
                                   answers private-network addresses only. Open http://<this Pi's address>:<port>/ on a phone.
    REPORT_POLL_SECONDS            default 30 (minimum 5): how often this Pi looks for a queued 311 report. A report waits at most this long.
    DEVICE_RECHECK_SECONDS         default 600 (minimum 15): how often an assigned Pi re-reads its station assignment from the database.
                                   A Pi with no station assigned still looks every 15 s. Restart the service to pick up a change at once.
    DEVICE_SEEN_SECONDS            default 300 (minimum 15): how often the Pi tells the database it is alive (devices.last_seen).
                                   The same message carries the Pi's health: CPU temperature (now and the highest since the last
                                   message), the firmware's throttle flags and whether the fan is on (devices_health.sql adds the columns).
    HOT_WARN_C                     default 75: log a warning when the CPU reaches this temperature (the Pi 4 slows itself near 80)
    WIFI_WARN_DBM                  default -75: log a warning when the Wi-Fi signal is weaker than this (-67 or stronger is solid;
                                   wifi_signal.sql stores the signal with the alive message)
    ROLE                           'meter' (default) or 'filer': the one Pi at home that files every station's 311 reports. Its token
                                   comes from issue_filer_token (report_filer.sql). It has no sensor, microphone or station.
    FILE_311                       default 1: this meter files its own station's 311 reports. 0 = it doesn't (the filer Pi does), and
                                   the browser library is never loaded (setup.sh sets 0 on new meters). Always on for the filer.
    MAX_311_REPORTS_PER_DAY        default 1 (0 = unlimited)
    SUBMIT_311                     default 1 (set 0 to test without filing real reports)
    CLOCK_GUARD                    default 1: until the Pi's clock has been set from the internet (NTP), nothing is uploaded. Events are
                                   still recorded, and their times are corrected once the clock is set (a Pi 4 has no battery clock, so
                                   after a power cut it restarts at the time it last shut down). Set 0 only on a Pi with a battery-backed
                                   RTC module.
    SENSOR_STALL_SECONDS           default 120: the service watchdog (WatchdogSec in the systemd unit, set by setup.sh) restarts the
                                   monitor if the sensor loop makes no progress for this long, or if any worker thread has died.
                                   Each restart is noted in restarts.log and sent with the alive message (devices_restarts.sql).
    SENSOR_POWER_GPIO              optional, e.g. 27: a GPIO that powers the sound sensor (the legacy sensor draws about 2 mA). With it set, a sensor that
                                   stays bad through SENSOR_POWER_CYCLE_AFTER reconnects (default 3) is switched off for 3 s and back
                                   on, at most once every SENSOR_POWER_CYCLE_MIN_GAP seconds (default 600). Unset = never power-cycled.
    SENSOR_SETTLE_SECONDS          default 1.5: after the sensor is powered on, readings are not taken until this long has passed (the maker
                                   says it can talk after ~100 ms but its sound readings need about a second to make sense).
    SENSOR_BUS_EN_GPIO             optional, e.g. 22: the EN pin of an I2C buffer (Adafruit TCA4307) between the Pi and the sensor. It is
                                   pulled low while the sensor is off, so the Pi's I2C pull-ups can't keep the sensor half-powered.
    Calibration                    each meter's correction comes from the database (calibration.sql): the station lookup returns
                                   this Pi's active dBA/dBC offsets, which are added to every reading (events, passes, minute
                                   summaries, live view). dBZ gets the dBC offset (the reference meter can't measure dBZ, and C
                                   and Z weighting are the same across the middle of the range, where a sensitivity error shows). Picked up at start-up and every DEVICE_RECHECK_SECONDS; the last one is kept
                                   in calibration.json so it still applies after a reboot with no internet. Offsets outside -5..+5 dB
                                   are refused. If the calibration names a sensor (sensor_uid) and a different sensor is attached, it
                                   is ignored until that sensor is checked.
    CAL_OFFSET_DBA / CAL_OFFSET_DBC   optional, e.g. -1.4 / 0: this Pi's own offsets, used INSTEAD of the database's (testing, or a
                                   Pi with STATION_ID set, which skips the lookup). Leave unset normally.
    Distance                       each monitor's distance from the center of the nearest lane (stations.sensor_distance_ft, set
                                   with save_station) comes with the station lookup. A passing vehicle's peak falls about 6 dB each
                                   time the distance doubles, so the event and pass limits are moved by 20 x log10(distance / 50 ft)
                                   and every monitor counts the same level at 50 ft: at 60 ft, 85 dBA becomes 83.4; at 40 ft, 86.9.
                                   Applied for 25 to 100 ft only; outside that the limits stay as set and a warning is logged.
                                   Readings themselves are never changed. The last distance is kept in station_distance.json for
                                   reboots without internet. A limit set in .env stays exactly as written: DECIBEL_THRESHOLD or
                                   LF_FLOOR_DB fixes both event limits, PASS_FLOOR_DBA or PASS_FLOOR_DBC fixes both pass floors.
    DISTANCE_ADJUST                default 1: set 0 to turn the distance adjustment off (limits as set, at any distance)
    LOG_LEVEL
"""
from __future__ import annotations

import json
import math
from collections import deque
import logging
import os
import queue
import signal
import subprocess
import sqlite3
import statistics
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import smbus2
from dotenv import load_dotenv

import pulse as pulse_mod   # OCT_PULSE: the pulse numbers of a pass (pulse.py, next to this file)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")  # real environment variables win over .env

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(levelname)s [%(threadName)s] %(message)s",  # journald adds timestamps
)
log = logging.getLogger("noise")


# =============================================================================
# CONFIG
# =============================================================================
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")      # the PUBLIC (publishable) key, the same one the website uses
DEVICE_TOKEN = os.getenv("DEVICE_TOKEN", "").strip()  # this Pi's own login (device_auth.sql: issue_device_token)
CLOUD_ENABLED = bool(SUPABASE_URL and SUPABASE_KEY and DEVICE_TOKEN)

STATION_ID_OVERRIDE = os.getenv("STATION_ID") or None
STATION_TZ = ZoneInfo(os.getenv("STATION_TZ", "America/Denver"))

DECIBEL_THRESHOLD = float(os.getenv("DECIBEL_THRESHOLD", 85.0))
LF_DELTA_THRESHOLD = float(os.getenv("LF_DELTA_THRESHOLD", 15.0))
AUDIO_CAPTURE = os.getenv("AUDIO_CAPTURE", "0") == "1"
AUDIO_CAPTURE_MAX = int(os.getenv("AUDIO_CAPTURE_MAX", 2000))
AUDIO_CAPTURE_FILE = Path(os.getenv("AUDIO_CAPTURE_FILE", "")) if os.getenv("AUDIO_CAPTURE_FILE") else None   # default: next to this file (set below)
AUDIO_PASS_CAPTURE = os.getenv("AUDIO_PASS_CAPTURE", "0") == "1"   # research: sound numbers for every pass, local file only (see below)
AUDIO_PASS_CAPTURE_MAX = int(os.getenv("AUDIO_PASS_CAPTURE_MAX", 3000))
AUDIO_PASS_CAPTURE_FILE = Path(os.getenv("AUDIO_PASS_CAPTURE_FILE", "")) if os.getenv("AUDIO_PASS_CAPTURE_FILE") else None
LF_FLOOR_DB = float(os.getenv("LF_FLOOR_DB", DECIBEL_THRESHOLD))
NEAR_MISS_GAP_DB = 10.0   # spotter page only (nothing is counted or uploaded differently): a pass the rules did not count, at the dBC floor, with at least this much bass gap, gets a "near miss" card
ALERT_COOLDOWN_SECONDS = float(os.getenv("ALERT_COOLDOWN_SECONDS", 5))
EVENT_MODE = os.getenv("EVENT_MODE", "episode").strip().lower()
if EVENT_MODE not in ("episode", "cooldown"):
    EVENT_MODE = "episode"
EPISODE_DROP_DB = float(os.getenv("EPISODE_DROP_DB", 6.0))
EPISODE_RISE_DB = float(os.getenv("EPISODE_RISE_DB", 6.0))
EPISODE_QUIET_SECONDS = max(1, int(float(os.getenv("EPISODE_QUIET_SECONDS", 3))))
EPISODE_HYSTERESIS_DB = float(os.getenv("EPISODE_HYSTERESIS_DB", 5.0))
EPISODE_MAX_SECONDS = float(os.getenv("EPISODE_MAX_SECONDS", 30))
EVENT_BASELINE_SECONDS = max(3, int(float(os.getenv("EVENT_BASELINE_SECONDS", 10))))
EVENT_BASELINE_MIN = max(3, EVENT_BASELINE_SECONDS // 2)   # fewer quiet seconds than this (e.g. right after another event): no baseline
EVENT_BASELINE_MAX_AGE = 60.0                              # quiet seconds older than this don't count
LOCAL_FEED_PORT = max(0, min(65535, int(float(os.getenv("LOCAL_FEED_PORT", 0) or 0))))   # 0 = off
MINUTE_SUMMARIES = os.getenv("MINUTE_SUMMARIES", "1").strip().lower() not in ("0", "false", "no", "off")
MINUTE_UPLOAD_SECONDS = max(60, int(float(os.getenv("MINUTE_UPLOAD_SECONDS", 300))))
MINUTE_BATCH_MAX = 60          # minute rows per upload request
MINUTE_KEEP_SYNCED_DAYS = 7    # uploaded minute rows kept on the Pi this long
MINUTE_KEEP_UNSYNCED_DAYS = 30 # rows that never uploaded are dropped after this long (the SD card is not an archive)
PASS_LOG = os.getenv("PASS_LOG", "1").strip().lower() not in ("0", "false", "no", "off")
OCT_BANDS = os.getenv("OCT_BANDS", "1").strip().lower() in ("1", "true", "yes", "on")   # on by default: acts only on an Oct sensor
_OCT_SERIES_RAW = os.getenv("OCT_SERIES", "0").strip().lower()
OCT_SERIES = _OCT_SERIES_RAW in ("1", "true", "yes", "on", "all")   # also needs OCT_BANDS
OCT_SERIES_ALL = _OCT_SERIES_RAW == "all"                           # "all": keep the series of every pass, not only events
OCT_PULSE = os.getenv("OCT_PULSE", "0").strip().lower() in ("1", "true", "yes", "on")   # also needs OCT_BANDS (an Oct sensor)
OCT_PULSE_TAVG_MS = max(16, min(125, int(float(os.getenv("OCT_PULSE_TAVG_MS", 31)))))   # sensor averaging time while OCT_PULSE is on
OCT_PULSE_STEP_S = 0.025       # seconds between pulse readings (about 40 a second, each read takes a few milliseconds)
PASS_FLOOR_DBA = float(os.getenv("PASS_FLOOR_DBA", 75.0))
PASS_FLOOR_DBC = float(os.getenv("PASS_FLOOR_DBC", 85.0))
# A lower pass floor for the night hours only (research: at night most passes are one vehicle, so the ordinary traffic can be
# recorded without several vehicles merging into one pass). Unset = off. Used exactly as set (never moved by the distance adjustment).
_night_dba = os.getenv("PASS_FLOOR_NIGHT_DBA", "").strip()
PASS_FLOOR_NIGHT_DBA = float(_night_dba) if _night_dba else None
_night_dbc = os.getenv("PASS_FLOOR_NIGHT_DBC", "").strip()
PASS_FLOOR_NIGHT_DBC = float(_night_dbc) if _night_dbc else None    # None: the night dBC floor is the day one
PASS_NIGHT_START_HOUR = int(float(os.getenv("PASS_NIGHT_START_HOUR", 22))) % 24   # local time (STATION_TZ), 24-hour clock
PASS_NIGHT_END_HOUR = int(float(os.getenv("PASS_NIGHT_END_HOUR", 6))) % 24
PASS_UPLOAD_SECONDS = MINUTE_UPLOAD_SECONDS
PASS_BATCH_MAX = 200           # passes per upload request (the database accepts up to 500)
HEARTBEAT_SECONDS = max(1.0, float(os.getenv("HEARTBEAT_SECONDS", 15)))
REPORT_POLL_SECONDS = max(5.0, float(os.getenv("REPORT_POLL_SECONDS", 30)))
DEVICE_RECHECK_SECONDS = max(15.0, float(os.getenv("DEVICE_RECHECK_SECONDS", 600)))
DEVICE_SEEN_SECONDS = max(15.0, float(os.getenv("DEVICE_SEEN_SECONDS", 300)))
HOT_WARN_C = float(os.getenv("HOT_WARN_C", 75))
WIFI_WARN_DBM = int(float(os.getenv("WIFI_WARN_DBM", -75)))
MAX_311_REPORTS_PER_DAY = int(os.getenv("MAX_311_REPORTS_PER_DAY", 1))
ROLE = os.getenv("ROLE", "meter").strip().lower()
if ROLE not in ("meter", "filer"):
    ROLE = "meter"
IS_FILER = ROLE == "filer"
FILE_311 = IS_FILER or os.getenv("FILE_311", "1").strip().lower() not in ("0", "false", "no", "off")
SUBMIT_311 = os.getenv("SUBMIT_311", "1") == "1"
CLOCK_GUARD = os.getenv("CLOCK_GUARD", "1") == "1"

SENSOR_STALL_SECONDS = max(30.0, float(os.getenv("SENSOR_STALL_SECONDS", 120)))
SENSOR_POWER_GPIO = int(os.getenv("SENSOR_POWER_GPIO")) if os.getenv("SENSOR_POWER_GPIO", "").strip() else None
SENSOR_BUS_EN_GPIO = int(os.getenv("SENSOR_BUS_EN_GPIO")) if os.getenv("SENSOR_BUS_EN_GPIO", "").strip() else None
SENSOR_POWER_CYCLE_AFTER = max(1, int(os.getenv("SENSOR_POWER_CYCLE_AFTER", 3)))
SENSOR_POWER_CYCLE_MIN_GAP = max(60.0, float(os.getenv("SENSOR_POWER_CYCLE_MIN_GAP", 600)))
SENSOR_SETTLE_SECONDS = max(0.0, float(os.getenv("SENSOR_SETTLE_SECONDS", 1.5)))
RESTART_LOG = BASE_DIR / "restarts.log"
CAL_FILE = BASE_DIR / "calibration.json"  # this Pi's last calibration from the database (never in the repo)
CAL_LIMIT_DB = 5.0                         # offsets bigger than this mean a faulty meter, not a calibration
CAL_ENV = {k: os.getenv(k, "").strip() for k in ("CAL_OFFSET_DBA", "CAL_OFFSET_DBC")}
# Distance adjustment (see "Distance" above): the limits as configured, which of them .env pins, and the adjustment range.
REFERENCE_DISTANCE_FT = 50.0                # New York's noise cameras and the site's comparisons use 50 ft
DISTANCE_ADJUST_MIN_FT, DISTANCE_ADJUST_MAX_FT = 25.0, 100.0   # where the 6 dB per doubling rule is fair (distance_norm.sql)
DISTANCE_ADJUST = os.getenv("DISTANCE_ADJUST", "1").strip().lower() not in ("0", "false", "no", "off")
DIST_FILE = BASE_DIR / "station_distance.json"   # this station's last distance from the database (never in the repo)
BASE_LIMITS = {"DECIBEL_THRESHOLD": DECIBEL_THRESHOLD, "LF_FLOOR_DB": LF_FLOOR_DB,
               "PASS_FLOOR_DBA": PASS_FLOOR_DBA, "PASS_FLOOR_DBC": PASS_FLOOR_DBC}
_set_in_env = {k for k in BASE_LIMITS if os.getenv(k, "").strip()}
EVENT_LIMITS_PINNED = bool(_set_in_env & {"DECIBEL_THRESHOLD", "LF_FLOOR_DB"})
PASS_FLOORS_PINNED = bool(_set_in_env & {"PASS_FLOOR_DBA", "PASS_FLOOR_DBC"})
PROCESS_STARTED = time.time()


DB_PATH = BASE_DIR / "noise_monitor.db"
METADATA_CACHE_TTL = 300  # seconds
RESYNC_MIN_AGE_SECONDS = 120  # don't resync rows the live push may still be sending

# --- PCB Artists Advanced I2C Sound Level Sensor (register map: 0xA0 legacy, 0xAD Oct) ---
I2C_BUS_NUM = int(os.getenv("I2C_BUS", 1))
DEVICE_ADDRESS = int(os.getenv("I2C_ADDRESS", "0x48"), 0)  # accepts 0x49 or 73
REG_VERSION = 0x00
REG_UNIQUE_ID = 0x01  # 0x01-0x04: 32-bit unique device ID
REG_SCRATCH = 0x05  # read/write test register: a value written here is lost when the sensor resets (vendor's reset check)
REG_RESET = 0x09
REG_LAEQ_FAST = 0x10  # 0x10/0x11 LAeq int/dec, 0x12/0x13 LCeq int/dec, 0x14/0x15 LZeq int/dec (all 125 ms Leq)
# VERSION values whose register map this code follows. The Oct (octave analyzer) sensor has the same registers as the legacy
# one plus a band-data page, which is read only when OCT_BANDS is on (see read_bands).
KNOWN_VERSIONS = {0xA0: "legacy", 0xAD: "Oct"}
VERSION_OCT = 0xAD
# Oct only (OCT_BANDS=1): the third-octave band page. PAGE (0x63) = 1 maps 27 bands to 0x64-0x99 as integer + hundredths bytes
# (dB SPL, unweighted); PAGE = 0 is the normal map. TAVG (0x07 high byte, 0x08 low byte, in ms) is the time constant the bands
# are averaged over; it returns to its 1000 ms default after any sensor reset, so it is written on every open.
REG_TAVG_H = 0x07
REG_TAVG_L = 0x08
REG_PAGE = 0x63
REG_BANDS = 0x64
N_BANDS = 27
OCT_TAVG_MS = 125
PULSE_BAND_FIRST, PULSE_BANDS = 3, 8   # OCT_PULSE reads bands 3 to 10 (40, 50, 63, 80, 100, 125, 160, 200 Hz): one 16-byte block. Before Dec 20 2026
#                                        it was bands 5 to 9 (63-160 Hz); for a few hours that day, bands 3 to 7 (40-100 Hz). Loud passes have
#                                        their strongest low tone at 40-63 Hz in most cases and at 125 Hz in some, so both are covered
PULSE_BAND_HZ = (40, 200)                # lowest and highest band read, saved with each pass's loudest-4-seconds window (pulse_peak.band_hz)
SCRATCH_MARKER = 0x5A  # written to REG_SCRATCH after every successful open; anything else read back later means the sensor reset
RESET_CLEAR_STATS = 0x1E  # reset peak, over/under counters, history, min/max (not a full reset)
SAMPLES_PER_WINDOW = 4  # 4 x 250 ms = 1 s window
MAX_VALID_DB = 140.0


# =============================================================================
# SHARED STATE
# =============================================================================
class State:
    station_id: str | None = STATION_ID_OVERRIDE  # None until resolved from Supabase
    latest: dict = {"dBA": 0.0, "dBC": 0.0, "timestamp": None}  # replaced whole, never mutated
    sensor_ok: bool = False
    total_submitted: int = 0
    audio_retry_at: float = 0.0  # monotonic time before which audio labels are not uploaded
    capture_retry_at: float = 0.0  # monotonic time before which training samples are not uploaded
    capture_count: int | None = None  # samples in the local file (counted on first use)
    capture_full_warned: bool = False
    sensor_warn_at: float = float("-inf")  # last time a "cannot open sensor" error was logged
    health: dict = {}  # latest Pi health reading (temperature, throttling, fan), replaced whole
    sensor_beat: float = time.monotonic()  # last time the sensor loop went round (the service watchdog checks it)
    threads_started: bool = False  # the worker threads are running (until then the watchdog only says "alive")
    power_cycles: int = 0  # sensor power-cycles since this run started
    last_restart: dict = {}  # the previous run's watchdog restart, from restarts.log: {"at": ..., "reason": ...}
    minutes_retry_at: float = 0.0  # monotonic time before which minute summaries are not uploaded (after a 404)
    passes_retry_at: float = 0.0   # the same for the pass log
    sensor_uid: str | None = None   # unique ID of the attached sound sensor (read when it is opened)
    sensor_model: str | None = None  # "legacy", "Oct" or "unknown 0xNN": from the sensor's VERSION register (read when it is opened)
    # Sensor status for the alive message (devices_sensor_status.sql), so a bad spell can be read from the database without
    # logging in to the Pi. A spell starts at the first failed second, but only counts once it lasts 10 s (the first reconnect):
    # the single bad seconds that come and go around a recovery are not spells.
    sensor_bad_since: str | None = None   # UTC time the current spell began; None while the sensor is giving valid readings
    sensor_last_fail: str | None = None   # the latest failed read: the raw bytes or the I2C error (kept after recovery)
    sensor_reconnects: int = 0            # reconnects in the current spell
    sensor_last_spell: dict = {}          # the latest finished spell: {"from": ..., "to": ..., "reconnects": n}


state = State()


class Calibration:
    """This Pi's dBA/dBC correction. Added to every reading as it comes off the sensor.

    Sources, in order: CAL_OFFSET_DBA/CAL_OFFSET_DBC in .env (if either is set), else the active calibration the database
    returns with the station lookup (saved to calibration.json for reboots without internet), else none (raw readings).
    """

    def __init__(self) -> None:
        self.row: dict | None = None  # the database's active calibration (or the saved copy)
        self.offsets = (0.0, 0.0)     # (dBA, dBC) in use; replaced whole, read by the sensor thread
        self.source = "none"          # none / env / database / ignored
        self.cal_id: int | None = None
        self._uid_seen: str | None = None
        self.env = self._from_env()
        if self.env is None:
            self.row = self._load_saved()
        self._resolve(announce=True)

    @staticmethod
    def _valid(x) -> float | None:
        try:
            v = float(x)
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) and abs(v) <= CAL_LIMIT_DB else None

    def _from_env(self) -> tuple[float, float] | None:
        if not any(CAL_ENV.values()):
            return None
        a, c = (self._valid(CAL_ENV[k] or 0) for k in ("CAL_OFFSET_DBA", "CAL_OFFSET_DBC"))
        if a is None or c is None:
            log.error("CAL_OFFSET_DBA/CAL_OFFSET_DBC in .env must be numbers between -%.0f and +%.0f dB (got %r / %r); "
                      "ignoring them", CAL_LIMIT_DB, CAL_LIMIT_DB, CAL_ENV["CAL_OFFSET_DBA"], CAL_ENV["CAL_OFFSET_DBC"])
            return None
        return a, c

    def _load_saved(self) -> dict | None:
        try:
            row = json.loads(CAL_FILE.read_text())
            return row if isinstance(row, dict) else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("Could not read %s (%s); starting without a saved calibration", CAL_FILE.name, exc)
            return None

    def _save(self) -> None:
        try:
            if self.row is None:
                CAL_FILE.unlink(missing_ok=True)
            else:
                tmp = CAL_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.row))
                tmp.replace(CAL_FILE)
        except OSError as exc:
            log.warning("Could not save %s: %s", CAL_FILE.name, exc)

    def _resolve(self, announce: bool = False) -> None:
        """Work out the offsets in use from .env / the database row / the attached sensor."""
        uid = state.sensor_uid
        self._uid_seen = uid
        before = (self.offsets, self.source, self.cal_id)
        if self.env is not None:
            offsets, source, cal_id = self.env, "env", None
        elif self.row is None:
            offsets, source, cal_id = (0.0, 0.0), "none", None
        else:
            a, c = self._valid(self.row.get("dba_offset")), self._valid(self.row.get("dbc_offset"))
            want_uid = (self.row.get("sensor_uid") or "").strip().lower() or None
            if a is None or c is None:
                offsets, source, cal_id = (0.0, 0.0), "ignored", self.row.get("id")
                warn_throttled("cal-range", "Calibration %s has offsets outside -%.0f..+%.0f dB (%r / %r): ignored",
                               self.row.get("id"), CAL_LIMIT_DB, CAL_LIMIT_DB, self.row.get("dba_offset"),
                               self.row.get("dbc_offset"), every=3600)
            elif want_uid and uid and uid.lower() != want_uid:
                offsets, source, cal_id = (0.0, 0.0), "ignored", self.row.get("id")
                warn_throttled("cal-uid", "Calibration %s was measured with sensor %s, but sensor %s is attached: ignoring "
                               "it (raw readings) until this sensor is checked", self.row.get("id"), want_uid, uid, every=3600)
            else:
                offsets, source, cal_id = (a, c), "database", self.row.get("id")
        self.offsets, self.source, self.cal_id = offsets, source, cal_id
        if announce or (self.offsets, self.source, self.cal_id) != before:
            if source in ("env", "database"):
                log.info("Calibration: dBA %+.1f, dBC %+.1f (%s%s)", offsets[0], offsets[1], source,
                         f", id {cal_id}" if cal_id is not None else "")
            elif not announce or source != "none":
                log.info("Calibration: none (raw readings)%s", " - correction ignored, see above" if source == "ignored" else "")

    def update_from_database(self, row: dict | None) -> None:
        """Called with the station lookup's "calibration" field (None: no active calibration for this Pi)."""
        if row is not None and not isinstance(row, dict):
            return
        if row != self.row:
            self.row = row
            self._save()
        if self.env is not None:
            if row is not None:
                warn_throttled("cal-env", "Using CAL_OFFSET_DBA/CAL_OFFSET_DBC from .env instead of the database's "
                               "calibration %s", row.get("id"), every=86400)
            return
        self._resolve()

    def apply(self, reading: tuple[float, float]) -> tuple[float, float]:
        if state.sensor_uid != self._uid_seen:  # a (re)connected or swapped sensor: re-check the sensor_uid guard
            self._resolve()
        a, c = self.offsets
        if a == 0.0 and c == 0.0:
            return reading
        return round(reading[0] + a, 2), round(reading[1] + c, 2)

    def apply_z(self, dbz: float | None) -> float | None:
        """dBZ with this meter's correction: the dBC offset (see Calibration in the notes at the top). Call after apply()."""
        if dbz is None:
            return None
        c = self.offsets[1]
        return dbz if c == 0.0 else round(dbz + c, 2)

    def report(self) -> dict:
        """Fields for the alive message (devices.cal_*): what this Pi is actually applying."""
        return {"cal_dba": self.offsets[0], "cal_dbc": self.offsets[1], "cal_id": self.cal_id,
                "cal_source": self.source, "sensor_uid": state.sensor_uid}


def distance_offset_db(distance_ft) -> float:
    """dB to take off the limits for a monitor this far from the lane (0 at 50 ft, or outside 25 to 100 ft, or unknown).
    The website works out the same number for each monitor's charts (triggerOffsetDb in index.html): keep them in step."""
    try:
        d = float(distance_ft)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(d) or not (DISTANCE_ADJUST_MIN_FT <= d <= DISTANCE_ADJUST_MAX_FT):
        return 0.0
    return round(20.0 * math.log10(d / REFERENCE_DISTANCE_FT), 1)


def _apply_limits(offset: float) -> None:
    """Set the limits the event and pass rules read (classify_event, pass_level). Rebinding a float is atomic, so the
    sensor thread always sees a whole value."""
    global DECIBEL_THRESHOLD, LF_FLOOR_DB, PASS_FLOOR_DBA, PASS_FLOOR_DBC
    ev = 0.0 if EVENT_LIMITS_PINNED else offset
    ps = 0.0 if PASS_FLOORS_PINNED else offset
    DECIBEL_THRESHOLD = round(BASE_LIMITS["DECIBEL_THRESHOLD"] - ev, 1)
    LF_FLOOR_DB = round(BASE_LIMITS["LF_FLOOR_DB"] - ev, 1)
    PASS_FLOOR_DBA = round(BASE_LIMITS["PASS_FLOOR_DBA"] - ps, 1)
    PASS_FLOOR_DBC = round(BASE_LIMITS["PASS_FLOOR_DBC"] - ps, 1)


class DistanceTrigger:
    """Moves the event and pass limits for this monitor's distance from the lane, so every monitor counts the same level at
    50 ft. The distance comes from the station row in the station lookup (saved to station_distance.json for reboots
    without internet). Readings are never changed: only the limits they are compared with."""

    def __init__(self) -> None:
        self.distance_ft: float | None = self._load_saved()
        self.offset = 0.0
        self._announced = False
        self._resolve(announce=True)
        self._announced = True

    @staticmethod
    def _load_saved() -> float | None:
        try:
            v = json.loads(DIST_FILE.read_text()).get("sensor_distance_ft")
            return float(v) if v is not None else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            log.warning("Could not read %s (%s); limits as set until the station lookup", DIST_FILE.name, exc)
            return None

    def _save(self) -> None:
        try:
            tmp = DIST_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"sensor_distance_ft": self.distance_ft}))
            tmp.replace(DIST_FILE)
        except OSError as exc:
            log.warning("Could not save %s: %s", DIST_FILE.name, exc)

    def _resolve(self, announce: bool = False) -> None:
        before = self.offset
        d = self.distance_ft
        offset = distance_offset_db(d) if DISTANCE_ADJUST else 0.0
        self.offset = offset
        _apply_limits(offset)
        if not (announce or offset != before):
            return
        if not DISTANCE_ADJUST:
            log.info("Distance adjustment off (DISTANCE_ADJUST=0): very loud from %.1f dBA as heard", DECIBEL_THRESHOLD)
        elif d is None:
            if before != 0.0 or self._announced:
                log.info("Distance from the lane unknown: very loud from %.1f dBA as heard", DECIBEL_THRESHOLD)
        elif offset == 0.0 and not (DISTANCE_ADJUST_MIN_FT <= d <= DISTANCE_ADJUST_MAX_FT):
            warn_throttled("dist-range", "This monitor is %g ft from the lane, outside %g-%g ft where the distance adjustment is "
                           "fair: limits NOT adjusted (very loud from %.1f dBA as heard). Re-site it, or set the limits in .env.",
                           d, DISTANCE_ADJUST_MIN_FT, DISTANCE_ADJUST_MAX_FT, DECIBEL_THRESHOLD, every=86400)
        else:
            log.info("Distance: %g ft from the lane, so very loud from %.1f dBA as heard (= %.0f dBA at %g ft); rumble floor "
                     "%.1f; passes from %.1f dBA / %.1f dBC%s", d, DECIBEL_THRESHOLD, BASE_LIMITS["DECIBEL_THRESHOLD"],
                     REFERENCE_DISTANCE_FT, LF_FLOOR_DB, PASS_FLOOR_DBA, PASS_FLOOR_DBC,
                     " (event limits pinned in .env)" if EVENT_LIMITS_PINNED else "")
            if PASS_FLOOR_NIGHT_DBA is not None or PASS_FLOOR_NIGHT_DBC is not None:
                log.info("Night passes (%02d:00 to %02d:00 local) from %s dBA / %s dBC", PASS_NIGHT_START_HOUR, PASS_NIGHT_END_HOUR,
                         PASS_FLOOR_DBA if PASS_FLOOR_NIGHT_DBA is None else PASS_FLOOR_NIGHT_DBA,
                         PASS_FLOOR_DBC if PASS_FLOOR_NIGHT_DBC is None else PASS_FLOOR_NIGHT_DBC)

    def update_from_station(self, row: dict | None) -> None:
        """Called with the station lookup's "station" row."""
        if not isinstance(row, dict) or "sensor_distance_ft" not in row:
            return
        v = row.get("sensor_distance_ft")
        try:
            d = float(v) if v is not None else None
        except (TypeError, ValueError):
            d = None
        changed = d != self.distance_ft
        if changed:
            self.distance_ft = d
            self._save()
        self._resolve(announce=changed)   # a new distance always says what the limits now are
push_queue: queue.Queue = queue.Queue(maxsize=200)  # Supabase writes
exceedance_queue: queue.Queue = queue.Queue(maxsize=50)  # events awaiting siren check + logging
siren_detector = None

submit_daily_summary_report = None


def case_number_in(message):  # the 311 module is missing or not loaded on this device: nothing to read
    return None


if FILE_311:  # a meter that doesn't file reports never loads the browser library (it matters on a 512 MB Pi Zero 2)
    try:
        from denver_311 import submit_daily_summary_report, case_number_in
    except ImportError:
        pass


# =============================================================================
# TIME HELPERS
# =============================================================================
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime | None = None) -> str:
    """Timezone-aware ISO string, e.g. 2026-09-29T18:04:11.250+00:00."""
    return (dt or utc_now()).astimezone(timezone.utc).isoformat(timespec="milliseconds")


def normalize_ts(ts: str) -> str:
    """Older SQLite rows are 'YYYY-MM-DD HH:MM:SS' (UTC, no offset); make the offset explicit."""
    ts = ts.replace(" ", "T")
    if ts.endswith("Z") or "+" in ts[10:] or "-" in ts[10:]:
        return ts
    return ts + "+00:00"


def local_day_bounds_utc(now: datetime | None = None) -> tuple[datetime, datetime]:
    """[start, end) of the station's local calendar day, expressed in UTC."""
    now_local = (now or utc_now()).astimezone(STATION_TZ)
    start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)  # wall-clock arithmetic, DST-safe
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def _fmt_hour(h: int) -> str:
    return f"{h % 12 or 12}:00 {'AM' if h < 12 else 'PM'}"


# =============================================================================
# CLOCK GUARD: is the Pi's clock right yet?
# =============================================================================
# A Pi 4 has no battery-backed clock. After a power cut it boots at the time it last shut down and only jumps to the
# right time once it reaches an internet time server. Events recorded before that jump would carry wrong times, so:
#   * until the clock is set, events are kept in SQLite (clock_ok = 0) with their position on the monotonic clock,
#     which counts seconds since boot and never jumps; nothing is uploaded, not even routine readings or "alive" messages;
#   * once it is set, each held event's real time is worked out as now - (seconds since boot now - seconds since boot then),
#     and the resync thread uploads it as usual;
#   * events from an earlier boot that never got a correct clock cannot be placed in time: they are marked clock_ok = -1
#     and stay on the Pi, never uploaded.
def _read_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "unknown"


class ClockWatch:
    SYNC_FLAG = Path("/run/systemd/timesync/synchronized")  # created by systemd-timesyncd once it has set the clock

    def __init__(self, enabled: bool = CLOCK_GUARD, every: float = 5.0):
        self.enabled, self.every = enabled, every
        self._synced = not enabled
        self._checked = float("-inf")
        self._warned = float("-inf")
        self.boot_id = _read_boot_id()

    def _probe(self) -> bool:
        if self.SYNC_FLAG.exists():
            return True
        try:  # works with timesyncd and chrony alike
            out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                 capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return True  # no systemd tools (a development machine): nothing to check, trust the clock
        if out.returncode != 0:
            return True
        return out.stdout.strip() == "yes"

    @property
    def synced(self) -> bool:
        """True once the clock has been set from the network. Stays True for the rest of this run."""
        if self._synced:
            return True
        now = time.monotonic()
        if now - self._checked >= self.every:
            self._checked = now
            if self._probe():
                self._synced = True
                log.info("Clock is set from the network; held events will get corrected times and upload")
            elif now - self._warned >= 600:
                self._warned = now
                log.warning("Clock not set from the network yet (time server unreachable?). Recording events but uploading "
                            "nothing until it is. Check: timedatectl")
        return self._synced


clock = ClockWatch()


def mono_offset() -> float:
    """Wall clock minus monotonic clock. Constant while the clock is not being changed; jumps when NTP sets it."""
    return time.time() - time.monotonic()


# =============================================================================
# EVENT CLASSIFICATION
# =============================================================================
A_CLASSES = ("A", "A_LF")  # flagged by the dBA limit: what most ordinances (and our 311 reports) use


def classify_event(dba: float, dbc: float, relax_db: float = 0.0) -> str | None:
    """Classify one (dBA, dBC) pair measured at the same instant.

    relax_db lowers both level limits (not the dBC - dBA difference); it is used only to decide whether an
    event that is already open is still going, never to start one.

    A     dBA at/over the limit, low-frequency rule not met
    A_LF  dBA at/over the limit AND dBC is more than LF_DELTA_THRESHOLD above dBA
    LF    under the dBA limit, but dBC is more than LF_DELTA_THRESHOLD above dBA and
          dBA or dBC is at/over LF_FLOOR_DB (the events a dBA-only rule misses)
    None  not an event
    """
    over_limit = dba >= DECIBEL_THRESHOLD - relax_db
    lf_rule = (dbc - dba) > LF_DELTA_THRESHOLD and max(dba, dbc) >= LF_FLOOR_DB - relax_db
    if over_limit and lf_rule:
        return "A_LF"
    if over_limit:
        return "A"
    if lf_rule:
        return "LF"
    return None


def summarize_window(samples):
    """Reduce one window of simultaneous (dBA, dBC) pairs to a single (dBA, dBC, class) record.

    The flagged pair with the highest dBC wins; if nothing is flagged, the pair with the
    highest dBA. Levels are never mixed across samples, so dBC - dBA is a real difference.
    """
    if not samples:
        return None
    flagged = [(a, c, k) for a, c in samples if (k := classify_event(a, c))]
    if flagged:
        return max(flagged, key=lambda rec: rec[1])
    a, c = max(samples, key=lambda pair: pair[0])
    return a, c, None


def energy_mean_db(levels) -> float | None:
    """Energy (logarithmic) average of levels in dB: what a sound level meter's Leq does."""
    levels = list(levels)
    if not levels:
        return None
    return 10.0 * math.log10(sum(10.0 ** (x / 10.0) for x in levels) / len(levels))


def level_exceeded(sorted_levels, pct: float) -> float | None:
    """L_pct: the level exceeded pct % of the time (L10 near the top, L90 the background), nearest rank on ascending data."""
    n = len(sorted_levels)
    if not n:
        return None
    rank = max(1, math.ceil((100.0 - pct) / 100.0 * n))   # 1-based rank in ascending order
    return sorted_levels[min(n, rank) - 1]


def _count(values) -> dict:
    out = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


# =============================================================================
# RESEARCH MINUTES: every quarter-second reading, summarized once a minute
# =============================================================================
class MinuteAggregator:
    """Collects every (dBA, dBC) quarter-second reading of the current clock minute and, when the minute ends, returns one
    summary row: energy averages (LAeq/LCeq), maxima, L10/L50/L90, seconds that met the event rules, and 1-dB histograms of the
    quarter-second readings (so hourly percentiles and the Intermittency Ratio can be computed exactly later). Readings are
    the sensor's own 250 ms Leq values, so energy-averaging them gives a true Leq for the minute. A minute with a sensor or clock
    gap simply has fewer readings (n, out of about 240)."""

    def __init__(self):
        self.key = None
        self._reset(None)

    def _reset(self, key):
        self.key = key
        self.a, self.c, self.z = [], [], []
        self.seconds = self.sec_a = self.sec_lf = 0

    def add(self, epoch: float, samples, cls, zs=None) -> dict | None:
        """Feed one second (its readings, its event class, and its valid dBZ readings, if any). Returns the finished previous
        minute's row, if this second began a new minute."""
        key = int(epoch // 60)
        done = None
        if self.key is not None and key != self.key:
            done = self.finish()
        if self.key != key:
            self._reset(key)
        for a, c in samples:
            self.a.append(a)
            self.c.append(c)
        if zs:
            self.z.extend(zs)
        self.seconds += 1
        if cls in ("A", "A_LF"):
            self.sec_a += 1
        if cls in ("LF", "A_LF"):
            self.sec_lf += 1
        return done

    def discard(self) -> None:
        """Drop the minute in progress (used while the clock isn't set, so no row carries a wrong time)."""
        self._reset(None)

    def flush(self) -> dict | None:
        done = self.finish()
        self._reset(None)
        return done

    def finish(self) -> dict | None:
        if self.key is None or not self.a:
            return None
        sa, sc = sorted(self.a), sorted(self.c)
        r2 = lambda v: None if v is None else round(v, 2)
        hist = lambda vals: {str(k): n for k, n in sorted(_count(round(v) for v in vals).items())}
        row = {
            "minute_start": datetime.fromtimestamp(self.key * 60, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "n": len(self.a), "seconds": self.seconds,
            "laeq": r2(energy_mean_db(self.a)), "lceq": r2(energy_mean_db(self.c)),
            "lamax": r2(sa[-1]), "lcmax": r2(sc[-1]),
            "la10": r2(level_exceeded(sa, 10)), "la50": r2(level_exceeded(sa, 50)), "la90": r2(level_exceeded(sa, 90)),
            "lc10": r2(level_exceeded(sc, 10)), "lc50": r2(level_exceeded(sc, 50)), "lc90": r2(level_exceeded(sc, 90)),
            "sec_a": self.sec_a, "sec_lf": self.sec_lf,
            "hist_a": hist(self.a), "hist_c": hist(self.c),
        }
        if self.z:  # unweighted (dBZ); left out when the sensor gave none this minute (older firmware, or all invalid)
            sz = sorted(self.z)
            row.update({
                "nz": len(self.z), "lzeq": r2(energy_mean_db(self.z)), "lzmax": r2(sz[-1]),
                "lz10": r2(level_exceeded(sz, 10)), "lz50": r2(level_exceeded(sz, 50)), "lz90": r2(level_exceeded(sz, 90)),
            })
        return row


minute_agg = MinuteAggregator()


# =============================================================================
# PASS LOG: every loud pass, including the ones just under the event rules (research only)
# =============================================================================
def pass_floors(epoch: float | None = None) -> tuple[float, float]:
    """(dBA floor, dBC floor) for logging a pass at this moment (epoch seconds, default now): the usual floors, or the night
    floors (PASS_FLOOR_NIGHT_DBA / _DBC) between PASS_NIGHT_START_HOUR and PASS_NIGHT_END_HOUR local time, when those are set."""
    if PASS_FLOOR_NIGHT_DBA is None and PASS_FLOOR_NIGHT_DBC is None:
        return PASS_FLOOR_DBA, PASS_FLOOR_DBC
    hour = datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=STATION_TZ).hour
    a, b = PASS_NIGHT_START_HOUR, PASS_NIGHT_END_HOUR
    night = (a <= hour < b) if a < b else (hour >= a or hour < b) if a > b else False
    if not night:
        return PASS_FLOOR_DBA, PASS_FLOOR_DBC
    return (PASS_FLOOR_DBA if PASS_FLOOR_NIGHT_DBA is None else PASS_FLOOR_NIGHT_DBA,
            PASS_FLOOR_DBC if PASS_FLOOR_NIGHT_DBC is None else PASS_FLOOR_NIGHT_DBC)


def pass_level(dba: float, dbc: float, relax_db: float = 0.0, epoch: float | None = None) -> bool:
    """True when a second is loud enough to belong to a logged pass (dBA or dBC at or over its floor, less relax_db). The floors
    are those in force at epoch (default now): see pass_floors."""
    fa, fc = pass_floors(epoch)
    return dba >= fa - relax_db or dbc >= fc - relax_db


class PassTracker:
    """Like EpisodeTracker, but with the lower PASS_FLOOR_* limits and no event classes, audio or queues: it turns each loud
    sound into one row (when it started, its loudest second, the highest dBA and the highest dBC it reached, how long it lasted,
    its sound energy and the quiet level just before it), and notes whether any second of it also met the event rules, so
    near misses can be told apart from events. It opens, splits (a second vehicle), and closes by the same rules as events.
    Fed each second's quarter-second readings. For each scale it keeps the single reading where that scale peaked, with the
    other scale's level from that same reading (levels are never mixed across readings, as for events), so max_dbc minus
    dba_at_max_dbc is the true bass gap at the pass's bass peak."""

    def __init__(self, drop_db=6.0, rise_db=6.0, quiet_windows=3, hysteresis_db=5.0, max_seconds=30.0, gap_seconds=5.0,
                 baseline_seconds=10, baseline_min=5, baseline_max_age=60.0):
        self.drop_db, self.rise_db = drop_db, rise_db
        self.quiet_windows, self.hysteresis_db = quiet_windows, hysteresis_db
        self.max_seconds, self.gap_seconds = max_seconds, gap_seconds
        self.recent = deque(maxlen=max(1, int(baseline_seconds)))
        self.baseline_min, self.baseline_max_age = baseline_min, baseline_max_age
        self.active = False
        self.series = []                                  # Oct band readings of the open pass (OCT_SERIES), else empty
        self.series_max = int(max_seconds * 4) + 8        # a pass is at most max_seconds long: four readings a second, plus slack
        self.pulse = []                                   # (monotonic seconds, 40-200 Hz level dB) of the open pass (OCT_PULSE), else empty
        self.pulse_max = int(max_seconds * 45) + 50       # about 40 a second for at most max_seconds, plus slack
        self.capture = None                               # AUDIO_PASS_CAPTURE: called as capture(row, audio) when a pass closes; None = off
        self.audio_c = None                               # the audio that ended at the pass's loudest-dBC reading (only kept while capture is on)

    def reset(self) -> None:
        """Forget everything (used while the clock isn't set, so no row carries a wrong time)."""
        self.active = False
        self.series = []
        self.pulse = []
        self.audio_c = None
        self.recent.clear()

    def _series_add(self, epoch, readings) -> None:
        """OCT_SERIES: keep this second's band readings, each as [quarter-seconds since the pass started, 27 levels]. readings is
        a list of (sample number 0-3, 27 levels). Stops quietly at series_max readings."""
        if not OCT_SERIES or not readings:
            return
        # Placed by the clock to the nearest quarter second, not the nearest second: the windows run a little over a second, and
        # whole-second rounding now and then skipped a label, which looked like a second with no readings.
        base = int(round((epoch - self.start_epoch) * 4))
        if self.series:
            base = max(base, self.series[-1][0] + 1 - readings[0][0])   # never repeat a label if a window comes a touch early
        for i, levels in readings:
            if len(self.series) >= self.series_max:
                break
            self.series.append([base + i] + list(levels))

    def _pulse_add(self, pulse) -> None:
        """OCT_PULSE: keep this second's pulse readings, (monotonic seconds, level dB) each. Stops quietly at pulse_max."""
        if not OCT_PULSE or not pulse:
            return
        room = self.pulse_max - len(self.pulse)
        if room > 0:
            self.pulse.extend(pulse[:room])

    def _open(self, epoch, pa, pc, cls, zmax=None, bands_a=None, bands_c=None, readings=None, pulse=None, snapshot=None):
        """pa: the second's reading with the highest dBA, as (dBA, dBC); pc: its reading with the highest dBC; zmax: the
        second's highest dBZ reading (or None); bands_a / bands_c: the Oct's 27 band levels read with pa / pc (or None); readings:
        every band reading of this second (for OCT_SERIES)."""
        dba, dbc = pa[0], pc[1]
        recent = [(a, c) for e, a, c in self.recent if epoch - e <= self.baseline_max_age]
        if len(recent) >= self.baseline_min:
            self.base_dba = round(statistics.median(a for a, _ in recent), 2)
            self.base_dbc = round(statistics.median(c for _, c in recent), 2)
        else:
            self.base_dba = self.base_dbc = None
        self.active = True
        self.start_epoch = self.last_epoch = self.last_sound_epoch = epoch
        self.peak_epoch = epoch
        self.peak_a, self.peak_c = pa, pc      # (dBA, dBC) of one reading each
        self.bands_a, self.bands_c = bands_a, bands_c   # bands of those same two readings (research only; None if not read)
        self.is_event = cls is not None
        self.energy_a = self.energy_c = 0.0
        self.max_z, self.energy_z, self.z_missing = zmax, 0.0, False   # dBZ (research only; never decides the pass)
        self.series = []
        self._series_add(epoch, readings)
        self.pulse = []
        self._pulse_add(pulse)
        self.audio_c = self._take_audio(snapshot, epoch)
        self.quiet, self.windows = 0, 1
        self.peak_level = self.valley_level = max(dba, dbc)

    def _take_audio(self, snapshot, epoch):
        """AUDIO_PASS_CAPTURE: the audio that ended at this reading, or None (capture off, or the sound model is not ready)."""
        if self.capture is None or snapshot is None:
            return None
        try:
            return snapshot(epoch)
        except Exception:
            log.exception("Audio snapshot failed")   # research only: never let it lose the pass
            return None

    def _close(self, reason):
        when = lambda e: iso_utc(datetime.fromtimestamp(e, tz=timezone.utc))
        row = {
            "start_at": when(self.start_epoch), "peak_at": when(self.peak_epoch),
            "max_dba": round(self.peak_a[0], 2), "dbc_at_max_dba": round(self.peak_a[1], 2),
            "max_dbc": round(self.peak_c[1], 2), "dba_at_max_dbc": round(self.peak_c[0], 2),
            "duration_s": round(self.last_sound_epoch - self.start_epoch + 1.0, 1), "seconds": self.windows,
            "lae": round(10 * math.log10(self.energy_a), 2) if self.energy_a > 0 else None,
            "lce": round(10 * math.log10(self.energy_c), 2) if self.energy_c > 0 else None,
            "base_dba": self.base_dba, "base_dbc": self.base_dbc,
            "is_event": self.is_event, "ended": reason,
        }
        if self.max_z is not None:
            row["max_dbz"] = round(self.max_z, 2)
        # Oct band levels, only when read for the very reading that set the pass's peak (never from another reading)
        if self.bands_a is not None:
            row["bands_at_max_dba"] = list(self.bands_a)
        if self.bands_c is not None:
            row["bands_at_max_dbc"] = list(self.bands_c)
        # OCT_SERIES: every band reading of the pass, in order (stored apart from the pass, in noise_pass_series), for events only
        # unless OCT_SERIES=all: most passes are not events, and a series on each of them is most of the storage
        if self.series and (self.is_event or OCT_SERIES_ALL):
            row["bands_series"] = self.series
        # dBZ sound exposure only when every second of the pass had a dBZ reading (otherwise it would undercount)
        if self.energy_z > 0 and not self.z_missing:
            row["lze"] = round(10 * math.log10(self.energy_z), 2)
        # OCT_PULSE: how fast, how deep and how regular the low-frequency beating was (pulse.py); none for a pass too short to tell
        if self.pulse:
            try:
                row.update(pulse_mod.analyse(self.pulse) or {})
                peak = pulse_mod.peak_window(self.pulse)   # the loudest 4 s as raw readings, for working out other measures later
                if peak:
                    peak["band_hz"] = list(PULSE_BAND_HZ)   # which bands the readings are the power sum of (63-160 Hz rows have no band_hz)
                    row["pulse_peak"] = peak
            except Exception:
                log.exception("Pulse analysis error")   # research only: never let it lose the pass
        if self.capture is not None and self.audio_c is not None:
            try:
                self.capture(row, self.audio_c)   # hands the audio to the capture thread; the row itself never carries it
            except Exception:
                log.exception("Pass sound capture error")
        self.active = False
        self.series = []
        self.pulse = []
        self.audio_c = None
        return row

    def update(self, epoch, samples, event_cls, leq=None, zs=None, bands=None, pulse=None, snapshot=None):
        """Feed one second: its quarter-second (dBA, dBC) readings, the event class of that second (or None), its
        (LAeq, LCeq), and its valid quarter-second dBZ readings (research only). bands (research only, Oct): a list as long as
        samples, each item the 27 band levels read with that sample or None. pulse (research only, OCT_PULSE): this second's
        (monotonic seconds, 40-200 Hz level) readings, about 40 of them. snapshot (AUDIO_PASS_CAPTURE): returns the audio that
        ended at an epoch; taken at the pass's loudest-dBC reading. Returns the passes this second closed."""
        closed = []
        if not samples:
            return closed
        ia = max(range(len(samples)), key=lambda i: samples[i][0])   # the reading with the second's highest dBA
        ic = max(range(len(samples)), key=lambda i: samples[i][1])   # ... and with its highest dBC
        pa, pc = samples[ia], samples[ic]
        ba = bands[ia] if bands and len(bands) == len(samples) else None
        bc = bands[ic] if bands and len(bands) == len(samples) else None
        readings = ([(i, b) for i, b in enumerate(bands) if b is not None] if OCT_SERIES and bands and len(bands) == len(samples)
                    else None)
        dba, dbc = pa[0], pc[1]
        zmax = max(zs) if zs else None
        loud = pass_level(dba, dbc, 0.0, epoch)
        if self.active and epoch - self.last_epoch > self.gap_seconds:
            closed.append(self._close("gap"))
        if self.active and epoch - self.start_epoch >= self.max_seconds:
            closed.append(self._close("max_length"))
        if not self.active:
            if loud:
                self._open(epoch, pa, pc, event_cls, zmax, ba, bc, readings, pulse, snapshot)
            else:
                self.recent.append((epoch, dba, dbc))
        else:
            level = max(dba, dbc)
            self.last_epoch = epoch
            if loud and self.peak_level - self.valley_level >= self.drop_db and level - self.valley_level >= self.rise_db:
                closed.append(self._close("split"))
                self._open(epoch, pa, pc, event_cls, zmax, ba, bc, readings, pulse, snapshot)
            else:
                self._series_add(epoch, readings)
                self._pulse_add(pulse)
                if loud or pass_level(dba, dbc, self.hysteresis_db, epoch):
                    self.quiet = 0
                    self.windows += 1
                    self.last_sound_epoch = epoch
                    if loud:
                        if level > max(self.peak_a[0], self.peak_c[1]):
                            self.peak_epoch = epoch
                        if pa[0] > self.peak_a[0]:
                            self.peak_a, self.bands_a = pa, ba
                        if pc[1] > self.peak_c[1]:
                            self.peak_c, self.bands_c = pc, bc
                            if self.capture is not None:
                                self.audio_c = self._take_audio(snapshot, epoch)
                        if zmax is not None and (self.max_z is None or zmax > self.max_z):
                            self.max_z = zmax
                        self.is_event = self.is_event or event_cls is not None
                else:
                    self.quiet += 1
                if level > self.peak_level:
                    self.peak_level = self.valley_level = level
                else:
                    self.valley_level = min(self.valley_level, level)
                if self.quiet >= self.quiet_windows:
                    closed.append(self._close("quiet"))
        if self.active and leq is not None and leq[0] is not None and leq[1] is not None:
            self.energy_a += 10.0 ** (leq[0] / 10.0)
            self.energy_c += 10.0 ** (leq[1] / 10.0)
        if self.active:
            if zs:
                self.energy_z += 10.0 ** (energy_mean_db(zs) / 10.0)
            else:
                self.z_missing = True
        return closed

    def flush(self):
        return self._close("flush") if self.active else None


pass_tracker =PassTracker(EPISODE_DROP_DB, EPISODE_RISE_DB, EPISODE_QUIET_SECONDS, EPISODE_HYSTERESIS_DB, EPISODE_MAX_SECONDS,
                           baseline_seconds=EVENT_BASELINE_SECONDS, baseline_min=EVENT_BASELINE_MIN,
                           baseline_max_age=EVENT_BASELINE_MAX_AGE)


# =============================================================================
# EVENTS: from one-second records to one record per noise event
# =============================================================================
SEVERITY = {"A_LF": 3, "A": 2, "LF": 1}  # an event that reached the dBA limit is reported as that, even if a deep rumble came too


class EpisodeTracker:
    """Turns the stream of one-second records into ONE record per noise event.

    An event opens at the first second that meets the rules (classify_event) and closes when
      * the sound has been below the (slightly relaxed) limits for quiet_windows seconds, or
      * it falls drop_db below the event's own peak and then rises rise_db above that low point: a second vehicle, so
        the first event closes and a new one opens, or
      * it has lasted max_seconds (a longer sound becomes consecutive events), or
      * no record arrived for gap_seconds (the sensor dropped out).
    The record shows the event's most severe second (A_LF, then A, then LF; the highest dBC among equals), with its levels
    never mixed, the time of that second, its duration, and the audio that was playing at that second (via `snapshot`).
    """

    def __init__(self, drop_db=6.0, rise_db=6.0, quiet_windows=3, hysteresis_db=5.0, max_seconds=30.0, gap_seconds=5.0,
                 baseline_seconds=10, baseline_min=5, baseline_max_age=60.0):
        self.drop_db, self.rise_db = drop_db, rise_db
        self.quiet_windows, self.hysteresis_db = quiet_windows, hysteresis_db
        self.max_seconds, self.gap_seconds = max_seconds, gap_seconds
        self.active = False
        self.best = None
        # the quiet seconds (outside any event) just before now: (epoch, dBA, dBC)
        self.recent = deque(maxlen=max(1, int(baseline_seconds)))
        self.baseline_min, self.baseline_max_age = baseline_min, baseline_max_age
        self.base_dba = self.base_dbc = None

    def _baseline(self, epoch):
        """Median dBA and dBC of the recent quiet seconds, or (None, None) if there aren't enough of them."""
        recent = [(a, c) for e, a, c in self.recent if epoch - e <= self.baseline_max_age]
        if len(recent) < self.baseline_min:
            return None, None
        return (round(statistics.median(a for a, _ in recent), 2), round(statistics.median(c for _, c in recent), 2))

    def _consider(self, ts, epoch, dba, dbc, cls, snapshot):
        key = (SEVERITY[cls], dbc, dba)
        if self.best is not None and key <= self.best["key"]:
            return
        audio = None
        if snapshot is not None:
            try:
                audio = snapshot(epoch)
            except Exception:
                log.exception("Audio snapshot failed")
        self.best = {"key": key, "ts": ts, "epoch": epoch, "dba": dba, "dbc": dbc, "cls": cls, "audio": audio}

    def _open(self, ts, epoch, dba, dbc, cls, snapshot):
        self.active = True
        self.best = None
        self.base_dba, self.base_dbc = self._baseline(epoch)
        self.energy_a = self.energy_c = 0.0   # sum of each second's mean-square level (x 1 s): the event's sound exposure
        self.start_epoch = self.last_epoch = self.last_sound_epoch = epoch
        self.quiet = 0
        self.windows = 1
        self.peak_level = self.valley_level = max(dba, dbc)
        self._consider(ts, epoch, dba, dbc, cls, snapshot)

    def _close(self, reason):
        b = self.best
        episode = {
            "ts": b["ts"], "epoch": b["epoch"], "dba": b["dba"], "dbc": b["dbc"], "cls": b["cls"],
            "duration": round(self.last_sound_epoch - self.start_epoch + 1.0, 1),
            "windows": self.windows, "reason": reason, "audio": b["audio"],
            "base_dba": self.base_dba, "base_dbc": self.base_dbc,
            # sound exposure level of the event (dB re 1 s): its total sound energy, from each second's Leq (None if not fed)
            "lae": round(10 * math.log10(self.energy_a), 2) if self.energy_a > 0 else None,
            "lce": round(10 * math.log10(self.energy_c), 2) if self.energy_c > 0 else None,
        }
        self.active = False
        self.best = None
        return episode

    def update(self, ts, epoch, dba, dbc, cls, snapshot=None, leq=None):
        """Feed one second. Returns the events this second closed (usually none, sometimes one, rarely two).
        leq: optional (LAeq, LCeq) of the whole second, used for the event's sound exposure level."""
        closed = self._update(ts, epoch, dba, dbc, cls, snapshot)
        if self.active and leq is not None and leq[0] is not None and leq[1] is not None:
            self.energy_a += 10.0 ** (leq[0] / 10.0)
            self.energy_c += 10.0 ** (leq[1] / 10.0)
        return closed

    def _update(self, ts, epoch, dba, dbc, cls, snapshot):
        closed = []
        if self.active and epoch - self.last_epoch > self.gap_seconds:
            closed.append(self._close("gap"))
        if self.active and epoch - self.start_epoch >= self.max_seconds:
            closed.append(self._close("max_length"))
        if not self.active:
            if cls is not None:
                self._open(ts, epoch, dba, dbc, cls, snapshot)
            else:
                self.recent.append((epoch, dba, dbc))
            return closed

        level = max(dba, dbc)
        self.last_epoch = epoch
        if cls is not None and self.peak_level - self.valley_level >= self.drop_db and level - self.valley_level >= self.rise_db:
            closed.append(self._close("split"))
            self._open(ts, epoch, dba, dbc, cls, snapshot)
            return closed

        if cls is not None or classify_event(dba, dbc, self.hysteresis_db) is not None:
            self.quiet = 0
            self.windows += 1
            self.last_sound_epoch = epoch
            if cls is not None:
                self._consider(ts, epoch, dba, dbc, cls, snapshot)
        else:
            self.quiet += 1
        if level > self.peak_level:
            self.peak_level = self.valley_level = level
        else:
            self.valley_level = min(self.valley_level, level)
        if self.quiet >= self.quiet_windows:
            closed.append(self._close("quiet"))
        return closed

    def flush(self):
        return self._close("flush") if self.active else None


class CooldownGate:
    """The earlier behaviour: log a loud second, then ignore loud seconds for `cooldown` seconds; heartbeats otherwise."""

    def __init__(self, cooldown, heartbeat):
        self.cooldown, self.heartbeat = cooldown, heartbeat
        self.last_alert = self.last_heartbeat = float("-inf")

    def step(self, ts, epoch, dba, dbc, cls, mono, snapshot=None, leq=None):
        events, beat = [], False
        if cls:
            if mono - self.last_alert >= self.cooldown:
                self.last_alert = self.last_heartbeat = mono
                events.append({"ts": ts, "epoch": epoch, "dba": dba, "dbc": dbc, "cls": cls})
        elif mono - self.last_heartbeat >= self.heartbeat:
            self.last_heartbeat = mono
            beat = True
        return events, beat

    def flush(self):
        return []


class EpisodeGate:
    """One event per noise event (EpisodeTracker); ordinary heartbeat readings while it is quiet."""

    def __init__(self, tracker, heartbeat):
        self.tracker, self.heartbeat = tracker, heartbeat
        self.last_heartbeat = float("-inf")

    def step(self, ts, epoch, dba, dbc, cls, mono, snapshot=None, leq=None):
        events = self.tracker.update(ts, epoch, dba, dbc, cls, snapshot, leq=leq)
        beat = False
        if cls:
            self.last_heartbeat = mono
        elif mono - self.last_heartbeat >= self.heartbeat:
            self.last_heartbeat = mono
            beat = True
        return events, beat

    def flush(self):
        ep = self.tracker.flush()
        return [ep] if ep else []


def make_event_gate():
    if EVENT_MODE == "cooldown":
        return CooldownGate(ALERT_COOLDOWN_SECONDS, HEARTBEAT_SECONDS)
    tracker = EpisodeTracker(EPISODE_DROP_DB, EPISODE_RISE_DB, EPISODE_QUIET_SECONDS, EPISODE_HYSTERESIS_DB, EPISODE_MAX_SECONDS,
                             baseline_seconds=EVENT_BASELINE_SECONDS, baseline_min=EVENT_BASELINE_MIN,
                             baseline_max_age=EVENT_BASELINE_MAX_AGE)
    return EpisodeGate(tracker, HEARTBEAT_SECONDS)


event_gate = None  # set by sensor_loop; flushed on shutdown
local_feed = None  # set in main() when LOCAL_FEED_PORT is on: what the person spotting beside the meter sees (local_feed.py)


# =============================================================================
# LOCAL DATABASE (SQLite, WAL) - offline buffer for exceedances
# =============================================================================
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()  # `with sqlite3.connect()` alone does NOT close the connection


def init_db() -> None:
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS exceedances (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   timestamp TEXT NOT NULL,
                   peak_dba REAL NOT NULL,
                   peak_dbc REAL DEFAULT 0.0,
                   synced INTEGER DEFAULT 0,
                   is_siren INTEGER DEFAULT 0,
                   event_class TEXT,
                   audio_group TEXT,
                   audio_labels TEXT,
                   clock_ok INTEGER DEFAULT 1,
                   mono REAL,
                   boot_id TEXT
               )"""
        )
        existing = {row[1] for row in conn.execute("PRAGMA table_info(exceedances)")}
        for column, ddl in (
            ("synced", "INTEGER DEFAULT 0"),
            ("peak_dbc", "REAL DEFAULT 0.0"),
            ("is_siren", "INTEGER DEFAULT 0"),
            ("event_class", "TEXT"),
            ("audio_group", "TEXT"),
            ("audio_labels", "TEXT"),
            ("clock_ok", "INTEGER DEFAULT 1"),  # 1 = time is right, 0 = recorded before the clock was set, -1 = time unknown
            ("mono", "REAL"),  # monotonic seconds since boot at the event (only for clock_ok = 0)
            ("boot_id", "TEXT"),
            ("base_dba", "REAL"),  # median dBA of the quiet seconds before the event (EVENT_BASELINE_SECONDS)
            ("base_dbc", "REAL"),
            ("duration", "REAL"),  # event length in seconds
            ("lae", "REAL"),       # sound exposure level of the event, dBA re 1 s
            ("lce", "REAL"),
        ):
            if column not in existing:
                conn.execute(f"ALTER TABLE exceedances ADD COLUMN {column} {ddl}")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS minutes (
                   minute_start TEXT PRIMARY KEY,   -- UTC, ISO 8601
                   row TEXT NOT NULL,               -- the summary, as JSON
                   synced INTEGER DEFAULT 0
               )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS passes (
                   start_at TEXT PRIMARY KEY,       -- UTC, ISO 8601: when the pass began
                   row TEXT NOT NULL,               -- the pass, as JSON
                   synced INTEGER DEFAULT 0
               )"""
        )


def log_minute(row: dict | None) -> None:
    """Keep one minute summary on the Pi until it is uploaded."""
    if not row:
        return
    try:
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO minutes (minute_start, row, synced) VALUES (?, ?, 0)",
                         (row["minute_start"], json.dumps(row, separators=(",", ":"))))
    except sqlite3.Error:
        log.exception("Failed to store a minute summary")


def is_near_miss(row: dict | None) -> bool:
    """A closed pass that the event rules did not count but that reached the dBC floor with a bass gap (max_dbc minus the dBA read
    at that same moment) of NEAR_MISS_GAP_DB or more. The spotter page shows these as "near miss" cards so each can be labeled by ear."""
    if not row or row.get("is_event"):
        return False
    gap_dba = row.get("dba_at_max_dbc")
    return gap_dba is not None and row["max_dbc"] >= LF_FLOOR_DB and row["max_dbc"] - gap_dba >= NEAR_MISS_GAP_DB


def log_pass(row: dict | None) -> None:
    """Keep one pass on the Pi until it is uploaded."""
    if not row:
        return
    try:
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO passes (start_at, row, synced) VALUES (?, ?, 0)",
                         (row["start_at"], json.dumps(row, separators=(",", ":"))))
    except sqlite3.Error:
        log.exception("Failed to store a pass")


def log_exceedance(ts: str, dba: float, dbc: float, is_siren: bool, event_class: str,
                   audio_group: str | None = None, audio_labels: str | None = None,
                   clock_ok: bool = True, mono: float | None = None,
                   base_dba: float | None = None, base_dbc: float | None = None,
                   duration: float | None = None, lae: float | None = None, lce: float | None = None) -> int | None:
    try:
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO exceedances (timestamp, peak_dba, peak_dbc, synced, is_siren, event_class, "
                "audio_group, audio_labels, clock_ok, mono, boot_id, base_dba, base_dbc, duration, lae, lce) "
                "VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ts, dba, dbc, int(is_siren), event_class, audio_group, audio_labels,
                 1 if clock_ok else 0, None if clock_ok else mono, None if clock_ok else clock.boot_id, base_dba, base_dbc,
                 duration, lae, lce),
            )
            return cur.lastrowid
    except sqlite3.Error:
        log.exception("Failed to log exceedance to SQLite")
        return None


def label_exceedance(row_id: int, is_siren: bool, audio_group: str | None, audio_labels: str | None) -> bool:
    """Add the siren check's answer to an event that was saved before it ran. False if the row could not be updated."""
    try:
        with db() as conn:
            cur = conn.execute("UPDATE exceedances SET is_siren = ?, audio_group = ?, audio_labels = ? WHERE id = ?",
                               (int(is_siren), audio_group, audio_labels, row_id))
            return cur.rowcount > 0
    except sqlite3.Error:
        log.exception("Failed to add the siren check to event %s", row_id)
        return False


def mark_synced(row_id: int) -> None:
    try:
        with db() as conn:
            conn.execute("UPDATE exceedances SET synced = 1 WHERE id = ?", (row_id,))
    except sqlite3.Error:
        log.exception("Failed to mark row %s synced", row_id)


def fix_presync_times() -> None:
    """Once the clock is set, give events recorded before that their real times (see CLOCK GUARD)."""
    if not clock.synced:
        return
    try:
        with db() as conn:
            rows = conn.execute("SELECT id, mono, boot_id FROM exceedances WHERE clock_ok = 0").fetchall()
            if not rows:
                return
            wall, mono_now = time.time(), time.monotonic()
            fixed = lost = 0
            for row_id, mono, boot_id in rows:
                if mono is not None and boot_id == clock.boot_id:
                    real = datetime.fromtimestamp(wall - (mono_now - mono), timezone.utc)
                    conn.execute("UPDATE exceedances SET timestamp = ?, clock_ok = 1 WHERE id = ?", (iso_utc(real), row_id))
                    fixed += 1
                else:  # from an earlier boot whose clock was never set: no way to know when it happened
                    conn.execute("UPDATE exceedances SET clock_ok = -1 WHERE id = ?", (row_id,))
                    lost += 1
        if fixed:
            log.info("Corrected the times of %d event(s) recorded before the clock was set; they will upload now", fixed)
        if lost:
            log.warning("%d event(s) from an earlier boot never got a correct clock; kept on the Pi (clock_ok = -1), not uploaded", lost)
    except sqlite3.Error:
        log.exception("Failed to correct event times")


# datetime(timestamp) normalises both the old and the new timestamp formats
def count_exceedances(start: datetime, end: datetime | None = None, classes=A_CLASSES) -> int:
    # rows written before event classes existed were all dBA exceedances, hence COALESCE
    marks = ",".join("?" * len(classes))
    sql = (
        "SELECT COUNT(*) FROM exceedances WHERE is_siren = 0 "
        f"AND COALESCE(event_class, 'A') IN ({marks}) AND datetime(timestamp) >= datetime(?)"
    )
    args = [*classes, iso_utc(start)]
    if end is not None:
        sql += " AND datetime(timestamp) < datetime(?)"
        args.append(iso_utc(end))
    try:
        with db() as conn:
            return conn.execute(sql, args).fetchone()[0]
    except sqlite3.Error:
        log.exception("Failed to count exceedances")
        return 0


def today_count() -> int:
    start, end = local_day_bounds_utc()
    return count_exceedances(start, end)


def today_lf_count() -> int:
    """Today's events flagged only by the low-frequency rule (under the dBA limit)."""
    start, end = local_day_bounds_utc()
    return count_exceedances(start, end, classes=("LF",))


def today_summary() -> dict:
    """Real numbers for the 311 report: count, peak dBA, busiest local hour."""
    start, end = local_day_bounds_utc()
    try:
        with db() as conn:
            rows = conn.execute(
                "SELECT timestamp, peak_dba FROM exceedances WHERE is_siren = 0 "
                "AND COALESCE(event_class, 'A') IN ('A', 'A_LF') "
                "AND datetime(timestamp) >= datetime(?) AND datetime(timestamp) < datetime(?)",
                (iso_utc(start), iso_utc(end)),
            ).fetchall()
    except sqlite3.Error:
        log.exception("Failed to build today's summary")
        rows = []

    per_hour: dict[int, int] = {}
    for ts, _ in rows:
        hour = datetime.fromisoformat(normalize_ts(ts)).astimezone(STATION_TZ).hour
        per_hour[hour] = per_hour.get(hour, 0) + 1

    window = None
    if per_hour:
        busiest = max(per_hour, key=per_hour.get)
        window = f"{_fmt_hour(busiest)} - {_fmt_hour((busiest + 1) % 24)}"

    return {
        "count": len(rows),
        "lf_count": count_exceedances(start, end, classes=("LF",)),
        "peak_dba": max((dba for _, dba in rows), default=0.0),
        "peak_window": window,
        "date": start.astimezone(STATION_TZ).strftime("%Y-%m-%d"),
    }


# =============================================================================
# SUPABASE (thin REST client, one requests.Session per thread)
# =============================================================================
class Supabase:
    def __init__(self, url: str, key: str, token: str = ""):
        self.url = url
        self.key = key
        self.token = token
        self._local = threading.local()

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update(
                {
                    "apikey": self.key,
                    "Authorization": f"Bearer {self.key}",
                    "Content-Type": "application/json",
                }
            )
            self._local.session = session
        return session

    def request(self, method, table, *, params=None, json=None, prefer=None, headers=None, timeout=8):
        merged = dict(headers or {})
        if prefer:
            merged["Prefer"] = prefer
        return self._session().request(
            method,
            f"{self.url}/rest/v1/{table}",
            params=params,
            json=json,
            headers=merged,
            timeout=timeout,
        )

    def rpc(self, function: str, *, timeout=8, **args):
        """Call one of the device functions (device_auth.sql). This Pi's token is added to every call; the database works out
        the station from it. A wrong or revoked token answers HTTP 403."""
        res = self.request("POST", f"rpc/{function}", json={"p_token": self.token, **args}, timeout=timeout)
        if res.status_code == 403:
            warn_throttled("token-403", "Supabase refused this Pi's DEVICE_TOKEN (revoked, mistyped, or never issued). Make a new one in "
                           "the SQL editor: select public.issue_device_token('%s', '<station id>');  then run ./setup.sh token",
                           get_cpu_serial(), every=600)
        elif res.status_code == 404:
            warn_throttled("rpc-404", "Supabase has no function %s: run device_auth.sql (PART 1) in the SQL editor. "
                           "Events stay on this Pi until then.", function, every=600)
        return res


sb = Supabase(SUPABASE_URL, SUPABASE_KEY, DEVICE_TOKEN)


def get_cpu_serial() -> str:
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("Serial"):
                    return line.split(":")[1].strip()
    except OSError:
        log.exception("Could not read /proc/cpuinfo")
    return "UNKNOWN_SERIAL"


_warn_times: dict[str, float] = {}


def warn_throttled(key: str, message: str, *args, every: float = 60.0) -> None:
    """Log a warning at most once per `every` seconds for each key."""
    now = time.monotonic()
    if now - _warn_times.get(key, float("-inf")) >= every:
        _warn_times[key] = now
        log.warning(message, *args)


calibration = Calibration()  # this Pi's dBA/dBC correction (needs warn_throttled, so it is created here)
distance = DistanceTrigger()  # this monitor's limits for its distance from the lane (needs warn_throttled too)


def _post_reading(payload):
    """POST one noise_logs row. Returns the response, or None if the network failed."""
    try:
        return sb.rpc("device_push_reading", p_row=payload)  # stored, or recognised as a copy already stored: both answer 200
    except requests.RequestException as exc:
        warn_throttled("push-network", "Supabase push failed: %s", exc)
        return None


def push_reading(dba, dbc, ts, *, is_siren, event_class, row_id=None, audio_group=None, audio_labels=None,
                 base_dba=None, base_dbc=None, duration=None, lae=None, lce=None) -> bool:
    """POST one row to noise_logs. Returns True on success."""
    station_id = state.station_id
    if not (CLOUD_ENABLED and station_id):
        return False  # unassigned Pi: exceedances stay in SQLite and resync once we have an id
    payload = {
        "station_id": station_id,
        "timestamp": normalize_ts(ts),
        "dba": round(dba, 2),
        "dbc": round(dbc, 2),
        "is_siren": is_siren,
    }
    # is_exceedance is a generated column in the database, so it must not be sent.
    if event_class:  # needs the event_class column (see the SQL migration); omitted for heartbeats
        payload["event_class"] = event_class
    # the quiet level just before the event (event_baseline.sql). An older device_push_reading ignores these keys.
    if base_dba is not None and base_dbc is not None:
        payload["base_dba"] = round(base_dba, 2)
        payload["base_dbc"] = round(base_dbc, 2)
    # event length and sound exposure level (research_data.sql); an older device_push_reading ignores these keys
    if event_class and duration is not None:
        payload["duration_s"] = round(duration, 1)
    if event_class and lae is not None and lce is not None:
        payload["lae"] = round(lae, 2)
        payload["lce"] = round(lce, 2)
    with_audio = bool(audio_group) and time.monotonic() >= state.audio_retry_at
    if with_audio:  # needs the audio_group / audio_labels columns (noise_logs_audio.sql)
        payload["audio_group"] = audio_group
        if audio_labels:
            payload["audio_labels"] = json.loads(audio_labels) if isinstance(audio_labels, str) else audio_labels

    res = _post_reading(payload)
    if res is None:
        return False
    if with_audio and not res.ok and res.status_code == 400 and ("audio_group" in res.text or "audio_labels" in res.text):
        # The database doesn't have the audio columns yet: keep uploading events without them, and try again later.
        state.audio_retry_at = time.monotonic() + 600
        log.warning("noise_logs has no audio_group/audio_labels columns yet; uploading without audio labels. "
                    "Run noise_logs_audio.sql in Supabase.")
        payload.pop("audio_group", None)
        payload.pop("audio_labels", None)
        res = _post_reading(payload)
        if res is None:
            return False
    if not res.ok:
        warn_throttled(f"push-{res.status_code}", "Supabase push HTTP %s: %s", res.status_code, res.text[:200])
        return False
    if row_id:
        mark_synced(row_id)
    return True


def enqueue_push(**kwargs) -> bool:
    try:
        push_queue.put_nowait(kwargs)
        return True
    except queue.Full:
        return False  # exceedances are safe in SQLite; heartbeats are expendable


def push_worker() -> None:
    while True:
        kwargs = push_queue.get()
        try:
            push_reading(**kwargs)
        except Exception:
            log.exception("Unhandled error in push worker")
        finally:
            push_queue.task_done()


# --- station metadata ---------------------------------------------------------
_meta_cache: dict[str, tuple[float, dict]] = {}


def get_station_metadata(station_id: str | None, force: bool = False) -> dict:
    """Row from `stations` (id, name, address, latitude, longitude, ...), cached per station."""
    if not station_id:
        return {"id": None, "name": "Unassigned station", "address": None}
    now = time.time()
    cached = _meta_cache.get(station_id)
    if cached and not force and now - cached[0] < METADATA_CACHE_TTL:
        return cached[1]
    if CLOUD_ENABLED:
        try:
            res = sb.rpc("device_station")  # this Pi's own station row (with the private address the 311 filer needs)
            res.raise_for_status()
            row = (res.json() or {}).get("station")
            if row:
                _meta_cache[station_id] = (now, row)
                return row
        except (requests.RequestException, ValueError) as exc:
            log.warning("Station metadata lookup failed for %s: %s", station_id, exc)
    if cached:
        return cached[1]  # stale beats nothing
    return {"id": station_id, "name": f"Station {station_id}", "address": None}


# --- Pi health (temperature, throttling, fan) -----------------------------------
# Bits of `vcgencmd get_throttled`: the low ones are "happening now", the 0x10000+ ones "has happened since boot".
_THROTTLE_NOW = {0x1: "under-voltage", 0x2: "frequency capped", 0x4: "throttled", 0x8: "soft temperature limit"}
_THROTTLE_SINCE_BOOT = 0xF0000


def _cpu_temp_c() -> float | None:
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def _throttled() -> int | None:
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5).stdout
        return int(out.strip().split("=", 1)[1], 16)  # "throttled=0x50000"
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _fan_on() -> bool | None:
    """State of the fan driven by the gpio-fan overlay; None when there is no such fan."""
    for dev in Path("/sys/class/thermal").glob("cooling_device*"):
        try:
            if "fan" in (dev / "type").read_text().lower():
                return int((dev / "cur_state").read_text().strip()) > 0
        except (OSError, ValueError):
            continue
    return None


def _wifi_signal_dbm(path: str = "/proc/net/wireless") -> int | None:
    """Signal strength of the Wi-Fi link in dBm (about -30 strong ... -90 unusable); None on Ethernet or when not connected."""
    try:
        lines = Path(path).read_text().splitlines()[2:]
    except OSError:
        return None
    for line in lines:
        parts = line.replace(":", " ").split()  # iface status link level noise ...   e.g. wlan0 0000 60. -50. -256
        if len(parts) < 4:
            continue
        try:
            level = int(float(parts[3]))
        except ValueError:
            continue
        if level > 0:  # some drivers report 0-100 instead of dBm; that can't be compared, so leave it out
            return None
        if level < 0:
            return level
    return None


def _boot_time_iso() -> str | None:
    """When the Pi last booted (a reboot by the hardware watchdog or the network check shows up as a new boot time)."""
    try:
        up = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return iso_utc(datetime.fromtimestamp(time.time() - up, timezone.utc).replace(second=0, microsecond=0))


def _code_version() -> str | None:
    """The git version of the code in this folder ('-dirty' = edited on the Pi); None if it can't be read."""
    try:
        res = subprocess.run(["git", "-C", str(BASE_DIR), "describe", "--always", "--dirty"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout.strip() or None if res.returncode == 0 else None


# Read once, at start-up: it names the code that is running, not whatever is pulled into the folder later.
CODE_VERSION = _code_version()


def bands_mode() -> str | None:
    """What this meter records of the Oct band levels, for the alive message: 'off' (a legacy sensor, an unknown one, or OCT_BANDS=0),
    'peaks' (the 27 bands at each pass's dBA and dBC peaks) or 'series' (every band reading of each pass, OCT_SERIES). None until
    the sensor has been opened once, because the model is not known before that."""
    if state.sensor_model is None:
        return None
    if OCT_BANDS and state.sensor_model == KNOWN_VERSIONS[VERSION_OCT]:
        return "series" if OCT_SERIES else "peaks"
    return "off"


class HealthWatch:
    """Samples the Pi's health about once a minute and keeps the hottest reading between heartbeats."""

    def __init__(self) -> None:
        self.max_c: float | None = None
        self.hot_warned = False
        self.flags_warned = 0
        self.wifi_min: int | None = None
        self.wifi_warned = False

    def sample(self) -> dict:
        temp, flags, fan = _cpu_temp_c(), _throttled(), _fan_on()
        if temp is not None:
            self.max_c = temp if self.max_c is None else max(self.max_c, temp)
            if temp >= HOT_WARN_C and not self.hot_warned:
                log.warning("Pi is running hot: %.1f C (fan %s)", temp, {True: "on", False: "off", None: "not detected"}[fan])
                self.hot_warned = True
            elif temp < HOT_WARN_C - 5:
                self.hot_warned = False
        if flags is not None and flags & 0xF and flags != self.flags_warned:
            now_flags = [name for bit, name in _THROTTLE_NOW.items() if flags & bit]
            log.warning("Pi firmware reports: %s (throttled=0x%X)", ", ".join(now_flags), flags)
            self.flags_warned = flags
        wifi = _wifi_signal_dbm()
        if wifi is not None:
            self.wifi_min = wifi if self.wifi_min is None else min(self.wifi_min, wifi)
            if wifi < WIFI_WARN_DBM and not self.wifi_warned:
                log.warning("Wi-Fi signal is weak: %d dBm (weaker than %d will drop out; move the meter or add an access point/extender)",
                            wifi, WIFI_WARN_DBM)
                self.wifi_warned = True
            elif wifi >= WIFI_WARN_DBM + 5:
                self.wifi_warned = False
        state.health = {"cpu_temp_c": temp, "throttled": flags, "fan_on": fan, "wifi_signal_dbm": wifi, "at": iso_utc()}
        return state.health

    def report(self) -> dict:
        """Fields for the devices row; resets the running maximum."""
        h = state.health or self.sample()
        flags = h.get("throttled")
        out = {
            "cpu_temp_c": None if h.get("cpu_temp_c") is None else round(h["cpu_temp_c"], 1),
            "cpu_temp_max_c": None if self.max_c is None else round(self.max_c, 1),  # hottest since the last report
            "throttled": None if flags is None else f"0x{flags:X}",
            "throttled_now": None if flags is None else bool(flags & 0xF),
            "throttled_since_boot": None if flags is None else bool(flags & _THROTTLE_SINCE_BOOT),
            "fan_on": h.get("fan_on"),
            # Wi-Fi signal (wifi_signal.sql adds the columns; until then the database ignores these)
            "wifi_signal_dbm": h.get("wifi_signal_dbm"),
            "wifi_signal_min_dbm": self.wifi_min,  # weakest since the last report
            # Restarts (devices_restarts.sql adds the columns; until then the database ignores these)
            "booted_at": _boot_time_iso(),
            "monitor_started_at": iso_utc(datetime.fromtimestamp(PROCESS_STARTED, timezone.utc)),
            "last_watchdog_at": state.last_restart.get("at"),
            "last_watchdog_reason": state.last_restart.get("reason"),
            "sensor_power_cycles": state.power_cycles,
            # Sensor status (devices_sensor_status.sql adds the columns; until then the database ignores these)
            "sensor_ok": state.sensor_ok,
            "sensor_bad_since": state.sensor_bad_since,
            "sensor_last_fail": state.sensor_last_fail,
            "sensor_reconnects": state.sensor_reconnects,
            "sensor_last_bad_from": state.sensor_last_spell.get("from"),
            "sensor_last_bad_to": state.sensor_last_spell.get("to"),
            # Which code is running (device_history.sql adds the column; until then the database ignores this)
            "code_version": CODE_VERSION,
            # Which sensor and what is recorded with it (devices_sensor_model.sql adds the columns; until then the database ignores these)
            "sensor_model": state.sensor_model,
            "bands_mode": bands_mode(),
            # Calibration in use (calibration.sql adds the columns; until then the database ignores these)
            **calibration.report(),
        }
        self.max_c = None  # the next report's maximum starts from the next sample
        self.wifi_min = None
        return out


# --- device identity + heartbeat ---------------------------------------------
def device_loop() -> None:
    """Learn this Pi's station from its DEVICE_TOKEN (device_station) and keep devices.last_seen fresh (device_seen)."""
    serial = get_cpu_serial()
    log.info("Hardware serial: %s", serial)
    last_lookup = last_seen_sent = last_health = float("-inf")  # monotonic times of the last lookup, "alive" message and health sample
    health = HealthWatch()
    login_logged = False
    while True:
        try:
            if time.monotonic() - last_health >= 60:
                health.sample()
                last_health = time.monotonic()
            if CLOUD_ENABLED:
                now = time.monotonic()
                # Every request here counts toward the database's egress, so an assigned Pi asks rarely.
                # A Pi with no station keeps asking every 15 s, so a new assignment is noticed quickly.
                # (The filer has no station, so it asks at the slow pace.)
                if not STATION_ID_OVERRIDE and ((not state.station_id and not IS_FILER) or now - last_lookup >= DEVICE_RECHECK_SECONDS):
                    res = sb.rpc("device_station")
                    res.raise_for_status()
                    last_lookup = now
                    info = res.json() or {}
                    assigned = info.get("station_id")
                    if info.get("station"):
                        _meta_cache[assigned] = (time.time(), info["station"])  # saves a second lookup for the 311 filer
                        distance.update_from_station(info["station"])           # this monitor's limits for its distance
                    if "calibration" in info:  # calibration.sql installed: this Pi's active correction, or null for none
                        calibration.update_from_database(info["calibration"])
                    if not login_logged:
                        log.info("Device login OK: token belongs to Pi %s, station %s", info.get("hardware_serial"), assigned)
                        login_logged = True
                    if info.get("hardware_serial") and info["hardware_serial"] != serial:
                        warn_throttled("token-serial", "This DEVICE_TOKEN was issued for Pi %s, but this Pi is %s (token copied from "
                                       "another Pi?). Issue this Pi its own token.", info["hardware_serial"], serial, every=3600)
                    if assigned != state.station_id:
                        log.info("Station id is now %r (was %r)", assigned, state.station_id)
                        state.station_id = assigned
                    if not assigned and not IS_FILER:
                        log.warning("Pi %s has no station assigned in `devices`; not uploading", serial)
                # The database stamps last_seen with its own clock. Still say nothing until this Pi's clock is set: a Pi that
                # cannot reach a time server usually cannot upload either, and the quiet-Pi alert should then report it.
                if now - last_seen_sent >= DEVICE_SEEN_SECONDS and clock.synced:
                    res = sb.rpc("device_seen", p_health=health.report())
                    if not res.ok:
                        log.warning("Could not send the alive message: HTTP %s %s", res.status_code, res.text[:200])
                    last_seen_sent = now
        except (requests.RequestException, ValueError) as exc:
            log.warning("Device heartbeat failed: %s", exc)
        time.sleep(30 if (state.station_id or IS_FILER) else 15)


# --- resync -------------------------------------------------------------------
def resync_offline_records() -> None:
    """Push exceedances that never made it to Supabase (offline, queue overflow, unassigned)."""
    while True:
        try:
            fix_presync_times()
            while state.station_id and CLOUD_ENABLED and clock.synced:
                cutoff = iso_utc(utc_now() - timedelta(seconds=RESYNC_MIN_AGE_SECONDS))
                with db() as conn:
                    rows = conn.execute(
                        "SELECT id, peak_dba, peak_dbc, timestamp, is_siren, COALESCE(event_class, 'A'), audio_group, audio_labels, "
                        "base_dba, base_dbc, duration, lae, lce "
                        "FROM exceedances "
                        "WHERE synced = 0 AND COALESCE(clock_ok, 1) = 1 AND datetime(timestamp) < datetime(?) ORDER BY id LIMIT 50",
                        (cutoff,),
                    ).fetchall()
                if not rows:
                    break
                failed = False
                for row_id, dba, dbc, ts, is_siren, event_class, audio_group, audio_labels, base_dba, base_dbc, duration, lae, lce in rows:
                    if not push_reading(dba, dbc, ts, is_siren=bool(is_siren), event_class=event_class, row_id=row_id,
                                        audio_group=audio_group, audio_labels=audio_labels,
                                        base_dba=base_dba, base_dbc=base_dbc, duration=duration, lae=lae, lce=lce):
                        failed = True
                        break
                if failed:
                    break
        except Exception:
            log.exception("Resync error")
        time.sleep(60)


def minute_uploader() -> None:
    """Uploads the stored minute summaries in batches (one request every MINUTE_UPLOAD_SECONDS) and tidies the local table."""
    while True:
        time.sleep(MINUTE_UPLOAD_SECONDS)
        try:
            minute_upload_pass()
        except Exception:
            log.exception("Minute uploader error")


def minute_upload_pass() -> int:
    """One pass: prune old local rows, then upload unsent minutes in batches. Returns how many minutes were uploaded."""
    with db() as conn:
        conn.execute("DELETE FROM minutes WHERE synced = 1 AND minute_start < ?",
                     (iso_utc(utc_now() - timedelta(days=MINUTE_KEEP_SYNCED_DAYS)),))
        conn.execute("DELETE FROM minutes WHERE synced = 0 AND minute_start < ?",
                     (iso_utc(utc_now() - timedelta(days=MINUTE_KEEP_UNSYNCED_DAYS)),))
    if not (CLOUD_ENABLED and state.station_id and clock.synced) or time.monotonic() < state.minutes_retry_at:
        return 0
    sent = 0
    for _ in range(10):  # catch up after an outage, up to 600 minutes per pass
        with db() as conn:
            rows = conn.execute("SELECT minute_start, row FROM minutes WHERE synced = 0 ORDER BY minute_start LIMIT ?",
                                (MINUTE_BATCH_MAX,)).fetchall()
        if not rows:
            break
        try:
            res = sb.rpc("device_push_minutes", p_rows=[json.loads(r) for _, r in rows], timeout=15)
        except requests.RequestException as exc:
            warn_throttled("minutes-network", "Minute summaries upload failed: %s", exc)
            break
        if res.status_code == 404:
            warn_throttled("minutes-404", "Supabase has no device_push_minutes yet: run research_data.sql. Minute summaries "
                           "are kept on this Pi meanwhile.", every=3600)
            state.minutes_retry_at = time.monotonic() + 3600
            break
        if not res.ok:
            warn_throttled(f"minutes-{res.status_code}", "Minute summaries upload HTTP %s: %s", res.status_code, res.text[:200])
            break
        with db() as conn:
            conn.executemany("UPDATE minutes SET synced = 1 WHERE minute_start = ?", [(m,) for m, _ in rows])
        sent += len(rows)
    return sent


def pass_uploader() -> None:
    """Uploads the stored passes in batches (one request every PASS_UPLOAD_SECONDS) and tidies the local table."""
    while True:
        time.sleep(PASS_UPLOAD_SECONDS)
        try:
            pass_upload_pass()
        except Exception:
            log.exception("Pass uploader error")


def pass_upload_pass() -> int:
    """One pass of the uploader: prune old local rows, then upload unsent passes in batches. Returns how many were uploaded."""
    with db() as conn:
        conn.execute("DELETE FROM passes WHERE synced = 1 AND start_at < ?",
                     (iso_utc(utc_now() - timedelta(days=MINUTE_KEEP_SYNCED_DAYS)),))
        conn.execute("DELETE FROM passes WHERE synced = 0 AND start_at < ?",
                     (iso_utc(utc_now() - timedelta(days=MINUTE_KEEP_UNSYNCED_DAYS)),))
    if not (CLOUD_ENABLED and state.station_id and clock.synced) or time.monotonic() < state.passes_retry_at:
        return 0
    sent = 0
    for _ in range(10):  # catch up after an outage, up to 2,000 passes per round
        with db() as conn:
            rows = conn.execute("SELECT start_at, row FROM passes WHERE synced = 0 ORDER BY start_at LIMIT ?",
                                (PASS_BATCH_MAX,)).fetchall()
        if not rows:
            break
        try:
            res = sb.rpc("device_push_passes", p_rows=[json.loads(r) for _, r in rows], timeout=15)
        except requests.RequestException as exc:
            warn_throttled("passes-network", "Pass log upload failed: %s", exc)
            break
        if res.status_code == 404:
            warn_throttled("passes-404", "Supabase has no device_push_passes yet: run passes.sql. Passes are kept on this Pi "
                           "meanwhile.", every=3600)
            state.passes_retry_at = time.monotonic() + 3600
            break
        if not res.ok:
            warn_throttled(f"passes-{res.status_code}", "Pass log upload HTTP %s: %s", res.status_code, res.text[:200])
            break
        with db() as conn:
            conn.executemany("UPDATE passes SET synced = 1 WHERE start_at = ?", [(k,) for k, _ in rows])
        sent += len(rows)
    return sent


# =============================================================================
# 311 REPORT QUEUE (Supabase `pending_reports`)
# =============================================================================
def _finish_report(report_id, status: str, message: str = "", case_number: str | None = None) -> None:
    try:
        args = dict(p_id=str(report_id), p_status=status, p_message=message[:300])
        if case_number and status == "completed":
            args["p_case_number"] = case_number
        res = sb.rpc("device_report_finish", **args)
        if res.status_code == 404 and "p_case_number" in args:
            # Supabase has not had device_auth.sql re-run yet (it adds p_case_number): record the outcome without the number.
            log.warning("Supabase does not accept a case number yet: run device_auth.sql again. Recording report %s without it.", report_id)
            del args["p_case_number"]
            res = sb.rpc("device_report_finish", **args)
        if not res.ok or res.json() is not True:
            log.warning("Could not set report %s to %s: HTTP %s %s", report_id, status, res.status_code, res.text[:200])
    except (requests.RequestException, ValueError) as exc:
        log.warning("Could not set report %s to %s: %s", report_id, status, exc)


def _claim_report(report_id) -> bool:
    """Atomic pending -> processing; returns False if someone else got there first."""
    res = sb.rpc("device_report_step", p_id=str(report_id), p_from="pending", p_to="processing")
    return res.ok and res.json() is True


def _mark_submitting(report_id) -> bool:
    """processing -> submitting, recorded BEFORE Submit Case is clicked. If this cannot be saved, the form is not submitted.
    A row left in 'submitting' (the Pi died mid-submission) becomes 'unconfirmed' at the next start, never 'pending'."""
    try:
        res = sb.rpc("device_report_step", p_id=str(report_id), p_from="processing", p_to="submitting")
        if res.ok and res.json() is True:
            return True
        log.error("Could not mark report %s as submitting: HTTP %s %s", report_id, res.status_code, res.text[:200])
    except (requests.RequestException, ValueError) as exc:
        log.error("Could not mark report %s as submitting: %s", report_id, exc)
    return False


def _completed_count(station_id: str, since: datetime | None = None) -> int:
    """Reports this Pi's station has filed (the database takes the station from the token; station_id is kept for the callers)."""
    res = sb.rpc("device_completed_count", p_since=None if since is None else iso_utc(since))
    res.raise_for_status()
    return int(res.json())


def refresh_total_submitted(station_id: str) -> None:
    """Supabase is the source of truth for the submission count (no local counter file)."""
    try:
        state.total_submitted = _completed_count(station_id)  # (report_stats is a view over pending_reports: nothing to write)
    except (requests.RequestException, ValueError) as exc:
        log.warning("Could not refresh submission count: %s", exc)


def _report_context(report_id) -> dict:
    """The filer's view of a report it has claimed: the station row, its reports filed today, and today's numbers from the database
    (device_report_context, report_filer.sql), in the same shape the meter builds from its own records."""
    res = sb.rpc("device_report_context", p_id=str(report_id), timeout=20)
    res.raise_for_status()
    ctx = res.json() or {}
    s = ctx.get("summary") or {}
    hour = s.get("busiest_hour")
    summary = {
        "count": int(s.get("count") or 0),
        "lf_count": int(s.get("lf_count") or 0),
        "peak_dba": float(s.get("peak_dba") or 0.0),
        "peak_window": None if hour is None else f"{_fmt_hour(int(hour))} - {_fmt_hour((int(hour) + 1) % 24)}",
        "date": s.get("date") or local_day_bounds_utc()[0].astimezone(STATION_TZ).strftime("%Y-%m-%d"),
    }
    return {"summary": summary, "completed_today": int(ctx.get("completed_today") or 0), "station": ctx.get("station") or {}}


def _process_report(report: dict, station_id: str) -> None:
    report_id = report["id"]
    if not _claim_report(report_id):
        return
    log.info("Processing 311 report request %s for %s", report_id, station_id)

    if IS_FILER:  # this station's numbers come from the database: the filer has no records of its own
        try:
            ctx = _report_context(report_id)
        except (requests.RequestException, ValueError) as exc:
            log.error("Could not read the numbers for report %s (%s): %s", report_id, station_id, exc)
            return _finish_report(report_id, "failed", f"Could not read the station's numbers: {exc}"[:300])
        summary, completed_today, meta = ctx["summary"], ctx["completed_today"], ctx["station"]
    else:
        summary, completed_today, meta = today_summary(), None, None
    if summary["count"] == 0 and summary["lf_count"] == 0:
        return _finish_report(report_id, "rejected", "No flagged events recorded today")

    if MAX_311_REPORTS_PER_DAY:
        if completed_today is None:
            day_start, _ = local_day_bounds_utc()
            completed_today = _completed_count(station_id, since=day_start)
        if completed_today >= MAX_311_REPORTS_PER_DAY:
            return _finish_report(report_id, "rejected", "Daily report limit reached for this station")

    if meta is None:
        meta = get_station_metadata(station_id, force=True)
    address = meta.get("address")
    if not (meta.get("report_location") or "").strip():
        # Reports are filed only at the station's public point (2-3 blocks away), never at or near the host's address.
        return _finish_report(report_id, "failed", "No public report location set for this station (stations.report_location)")

    if not SUBMIT_311:
        return _finish_report(report_id, "rejected", "Dry run (SUBMIT_311=0)")
    if submit_daily_summary_report is None:
        return _finish_report(report_id, "failed", "311 module unavailable on this device")

    try:
        result = submit_daily_summary_report(
            total_count=summary["count"],
            summary_date=summary["date"],
            peak_db=summary["peak_dba"] or None,
            location_address=address,
            peak_window=summary["peak_window"],
            lf_count=summary["lf_count"],
            station_name=meta.get("name"),
            limit_dba=DECIBEL_THRESHOLD,
            lf_delta=LF_DELTA_THRESHOLD,
            lf_floor=LF_FLOOR_DB,
            distance_ft=meta.get("sensor_distance_ft"),  # this station's own distance (None -> the default in denver_311)
            report_location=meta.get("report_location"),  # the public point reports are filed at (required)
            corridor=meta.get("corridor"),                 # with segment: "Federal Blvd between W 32nd Ave and W 38th Ave"
            segment=meta.get("segment"),
            before_submit=lambda: _mark_submitting(report_id),
        )
        if isinstance(result, tuple) and len(result) == 3:
            ok, message, outcome = result
        else:  # an older denver_311.py: it cannot tell "nothing sent" from "may have been sent", so assume the worst
            ok, message = result if isinstance(result, tuple) else (bool(result), "")
            outcome = "completed" if ok else "unconfirmed"
    except Exception as exc:  # Playwright can fail in many ways; we cannot know whether Submit was clicked
        log.exception("311 submission crashed")
        ok, message, outcome = False, f"Crashed: {exc}. The case may or may not exist: check before filing again.", "unconfirmed"
    if outcome not in ("completed", "failed", "unconfirmed"):
        outcome = "completed" if ok else "unconfirmed"

    _finish_report(report_id, outcome, str(message), case_number_in(str(message)) if outcome == "completed" else None)
    if outcome == "completed":
        if IS_FILER:  # the filer has no station of its own, so there is no per-station total to give
            log.info("Report %s for %s completed", report_id, station_id)
        else:
            refresh_total_submitted(station_id)
            log.info("Report %s completed (total submitted: %s)", report_id, state.total_submitted)
    elif outcome == "unconfirmed":
        log.error("Report %s UNCONFIRMED (may or may not have been filed; will not retry): %s", report_id, message)
    else:
        log.error("Report %s failed (nothing was submitted): %s", report_id, message)


def report_listener() -> None:
    if not CLOUD_ENABLED:
        log.warning("Cloud disabled; 311 report listener not running")
        return
    if not FILE_311:
        log.info("311 filing is off on this meter (FILE_311=0): the filer Pi files this station's reports")
        return
    if IS_FILER:
        log.info("311 filer: filing the queued reports of every station")
    booted_for: str | None = None
    while True:
        found_work = False
        try:
            station_id = "*all stations*" if IS_FILER else state.station_id
            if station_id and clock.synced:  # a 311 report describes "today": wait until the Pi knows what day it is
                if booted_for != station_id:
                    # Rows left behind by a crashed run of this Pi (only the ones THIS Pi had picked up):
                    #   'submitting' -> 'unconfirmed': Submit Case may have been clicked, so never file it again automatically
                    #   'processing' -> 'pending': the form was never submitted, so it is safe to try again
                    # A 'submitting' row is never turned back into 'pending', whatever fails here.
                    sb.rpc("device_reports_recover").raise_for_status()  # both changes, done by the database
                    if not IS_FILER:
                        refresh_total_submitted(station_id)
                    booted_for = station_id
                res = sb.rpc("device_pending_reports", p_limit=5, timeout=10)
                res.raise_for_status()
                for report in res.json():
                    found_work = True
                    _process_report(report, report.get("station_id") if IS_FILER else station_id)
        except (requests.RequestException, ValueError) as exc:
            log.warning("Report listener network error: %s", exc)
        except Exception:
            log.exception("Report listener error")
        # Every look is a request that counts toward the database's egress, so an idle Pi looks only every REPORT_POLL_SECONDS.
        # After filing a report it looks again soon, in case more were queued behind it.
        time.sleep(5 if found_work else REPORT_POLL_SECONDS)


# =============================================================================
# SENSOR
# =============================================================================
class SoundSensor:
    """PCB Artists advanced I2C sound level sensor.

    Each level is an integer register plus a 0-99 decimal register. They are read together as
    one block so the integer and decimal parts always belong to the same sample (two separate
    reads can return e.g. 84 + .99 -> 85.99 across a rollover). A value of 0 means "not valid yet".
    """

    def __init__(self, bus_num: int, address: int):
        self.bus_num = bus_num
        self.address = address
        self.bus: smbus2.SMBus | None = None
        self.reset_done = False  # the stats reset is sent once per run, never on a reconnect (see open)
        self.marker_set = False  # SCRATCH_MARKER has been written to the sensor's test register in this run
        self.last_fail: str | None = None  # why the latest read_fast returned None: the raw bytes or the I2C error
        self.last_z: float | None = None   # LZeq fast (dBZ) from the latest read_fast, or None
        self.version: int | None = None    # VERSION register from the latest open
        self.last_bands_fail: str | None = None  # why the latest read_bands returned None

    @property
    def is_open(self) -> bool:
        return self.bus is not None

    @property
    def bands_on(self) -> bool:
        """True when this is an Oct sensor and OCT_BANDS is on: the band page is set up and read_bands() works."""
        return OCT_BANDS and self.version == VERSION_OCT and self.is_open

    def open(self) -> None:
        self.close()
        bus = smbus2.SMBus(self.bus_num)
        try:
            time.sleep(0.05)  # vendor: clear power-on "pop" values ~50 ms after power-up/reset
            version = bus.read_byte_data(self.address, REG_VERSION)
            try:
                uid = bytes(bus.read_i2c_block_data(self.address, REG_UNIQUE_ID, 4)).hex()
            except OSError:
                uid = "unknown"
            if uid != "unknown":
                state.sensor_uid = uid
            self.version = version
            state.sensor_model = KNOWN_VERSIONS.get(version, f"unknown 0x{version:02X}")
            if version in KNOWN_VERSIONS:
                log.info("Sensor VERSION 0x%02X (%s), unique ID %s", version, KNOWN_VERSIONS[version], uid)
                # Clear the sensor's stats once, at start-up. Not on reconnects: when readings go bad (meter-01, weekday
                # mornings in Oct 2026) resetting the sensor every attempt can only make it slower to come back.
                if not self.reset_done:
                    bus.write_byte_data(self.address, REG_RESET, RESET_CLEAR_STATS)
                    self.reset_done = True
                self._check_reset_marker(bus)
                if OCT_BANDS and version == VERSION_OCT:
                    self._setup_bands(bus)
            else:
                # The vendor warns against writing to registers on a version its map doesn't cover.
                log.warning(
                    "Sensor VERSION is 0x%02X (hardware v%d, firmware v%d), but the register map this code follows "
                    "documents only %s. Reading only; the start-up reset is skipped. "
                    "Check readings against a reference meter. Unique ID: %s",
                    version, version >> 4, version & 0xF,
                    ", ".join(f"0x{v:02X} ({name})" for v, name in KNOWN_VERSIONS.items()), uid,
                )
        except Exception:
            bus.close()
            raise
        # Just after power-up the sensor answers on the bus (~100 ms) before its sound readings are meaningful (about a second,
        # per the maker, Nov 2026). Wait out the rest of that, so a power cycle never feeds a made-up first second into a pass.
        wait = sensor_power.settle_remaining()
        if wait > 0:
            time.sleep(wait)
        self.bus = bus

    def _setup_bands(self, bus) -> None:
        """Oct only: the normal register page, and the 125 ms averaging time for the band levels (TAVG falls back to 1000 ms
        after any reset, so this runs on every open). A failure is logged and bands are simply not read: it never fails an open."""
        try:
            tavg = OCT_PULSE_TAVG_MS if OCT_PULSE else OCT_TAVG_MS   # OCT_PULSE: a short average, so fast beating is not smoothed away
            bus.write_byte_data(self.address, REG_PAGE, 0)
            bus.write_byte_data(self.address, REG_TAVG_H, (tavg >> 8) & 0xFF)   # high byte first
            bus.write_byte_data(self.address, REG_TAVG_L, tavg & 0xFF)
            log.info("Oct band recording on: sensor averaging time set to %d ms%s.", tavg,
                     " (OCT_PULSE: pulse numbers are measured, and the dBA/dBC levels may differ from a 125 ms meter)" if OCT_PULSE else "")
        except OSError as exc:
            log.warning("Could not set up the Oct band page (%s); bands are recorded only if a later open works.", exc)

    def _check_reset_marker(self, bus) -> None:
        """The vendor's reset check: a value written to the sensor's test register survives a reconnect but not a reset.
        After a power cycle it proves the sensor really lost power (a marker that is still there means it didn't: the I2C buffer
        or wiring is feeding it); at any other time a missing marker means the sensor reset by itself. Health aid only: it
        never fails an open, and only runs on a sensor whose register map this code follows."""
        try:
            seen = bus.read_byte_data(self.address, REG_SCRATCH)
        except OSError:
            return  # the sensor isn't answering yet: judge it at the next open
        cycled = sensor_power.expect_reset
        sensor_power.expect_reset = False
        if self.marker_set:
            if cycled and seen == SCRATCH_MARKER:
                log.warning("The sensor kept its test value through the power cycle, so it did not fully lose power. Check the "
                            "power GPIO wiring and that the I2C buffer is cutting the data lines while it is off.")
            elif cycled:
                log.info("Power cycle confirmed: the sensor reset (its test register is back to 0x%02X).", seen)
            elif seen != SCRATCH_MARKER:
                log.warning("The sensor reset by itself since it was last opened (test register read 0x%02X): a power dip or "
                            "a bus problem.", seen)
        try:
            bus.write_byte_data(self.address, REG_SCRATCH, SCRATCH_MARKER)
            self.marker_set = True
        except OSError:
            pass

    def close(self) -> None:
        if self.bus is not None:
            try:
                self.bus.close()
            except Exception:
                pass
            self.bus = None

    @staticmethod
    def _decode(integer: int, decimal: int) -> float | None:
        if decimal > 99:
            return None
        value = integer + decimal / 100.0
        return value if 0.0 < value <= MAX_VALID_DB else None

    def read_fast(self) -> tuple[float, float] | None:
        """(LAeq fast, LCeq fast) in dB, or None if the read failed / values not valid yet.
        The same read also fetches LZeq fast (unweighted): it is left in self.last_z (None if missing or not valid). dBZ is
        research-only, so a bad dBZ never fails the reading."""
        self.last_z = None
        for _ in range(2):  # one quick retry for the occasional [Errno 121]
            try:
                raw = self.bus.read_i2c_block_data(self.address, REG_LAEQ_FAST, 6)
            except OSError as exc:
                self.last_fail = f"I2C read error: {exc}"
                time.sleep(0.005)
                continue
            dba = self._decode(raw[0], raw[1])
            dbc = self._decode(raw[2], raw[3])
            if len(raw) >= 6:
                self.last_z = self._decode(raw[4], raw[5])
            if dba is None or dbc is None:
                # Kept for the log, so a bad spell shows whether the sensor sent zeros ("not valid yet"), an
                # over-range value or garbled decimals. Format: raw [dBA int, dBA dec, dBC int, dBC dec].
                bad = [name for name, v in (("dBA", dba), ("dBC", dbc)) if v is None]
                self.last_fail = f"raw {list(raw)} ({' and '.join(bad)} invalid)"
                return None  # the pair is only meaningful if both levels are valid
            self.last_fail = None
            return dba, dbc
        return None


    def read_bands(self) -> list[float] | None:
        """The Oct's 27 third-octave levels (20 Hz to 8 kHz, unweighted dB SPL, rounded to 0.1), or None. Switches to the band
        page, reads it, and always switches back, so the normal readings are never read from the wrong page. All or nothing:
        one invalid band (0 = not ready, a hundredths byte over 99, or over MAX_VALID_DB) throws the whole set away, so a stored
        set is always complete. Research only: a failure here never touches the dBA/dBC readings."""
        if not self.bands_on:
            return None
        bus = self.bus
        try:
            try:
                bus.write_byte_data(self.address, REG_PAGE, 1)
                raw = []
                # an SMBus block read holds at most 32 bytes, so the 54 band bytes take two reads
                for start, length in ((REG_BANDS, 32), (REG_BANDS + 32, 2 * N_BANDS - 32)):
                    raw += list(bus.read_i2c_block_data(self.address, start, length))
            finally:
                bus.write_byte_data(self.address, REG_PAGE, 0)
        except OSError as exc:
            self.last_bands_fail = f"I2C error: {exc}"
            return None
        if len(raw) != 2 * N_BANDS:
            self.last_bands_fail = f"short read ({len(raw)} bytes)"
            return None
        levels = [self._decode(raw[2 * i], raw[2 * i + 1]) for i in range(N_BANDS)]
        if any(v is None for v in levels):
            self.last_bands_fail = f"raw {raw} (a band is invalid)"
            return None
        self.last_bands_fail = None
        return [round(v, 1) for v in levels]

    def read_pulse(self) -> float | None:
        """OCT_PULSE: the level, in dB, of the 40-200 Hz bands together (power sum of eight bands, one 16-byte block read from the
        band page), or None. The page is always put back to 0. All or nothing: one invalid band throws the reading away.
        Research only: a failure here never touches the dBA/dBC readings."""
        if not self.bands_on:
            return None
        bus = self.bus
        try:
            try:
                bus.write_byte_data(self.address, REG_PAGE, 1)
                raw = list(bus.read_i2c_block_data(self.address, REG_BANDS + 2 * PULSE_BAND_FIRST, 2 * PULSE_BANDS))
            finally:
                bus.write_byte_data(self.address, REG_PAGE, 0)
        except OSError as exc:
            self.last_bands_fail = f"I2C error: {exc}"
            return None
        if len(raw) != 2 * PULSE_BANDS:
            return None
        levels = [self._decode(raw[2 * i], raw[2 * i + 1]) for i in range(PULSE_BANDS)]
        if any(v is None for v in levels):
            return None
        return pulse_mod.power_sum_db(levels)


def scan_i2c(bus_num: int) -> list[int] | None:
    """Addresses that answer on the bus (like `i2cdetect`), or None if the bus itself can't be opened."""
    try:
        bus = smbus2.SMBus(bus_num)
    except OSError:
        return None
    found = []
    try:
        for address in range(0x03, 0x78):
            try:
                bus.read_byte(address)
                found.append(address)
            except OSError:
                pass
    finally:
        bus.close()
    return found


def sensor_hint(exc: OSError) -> str:
    """Plain-language next step for a sensor that won't open."""
    if getattr(exc, "errno", None) == 2:  # no /dev/i2c-N
        return "The I2C bus isn't available: run `sudo raspi-config nonint do_i2c 0` and reboot."
    found = scan_i2c(I2C_BUS_NUM)
    if found is None:
        return f"Could not open I2C bus {I2C_BUS_NUM}: is I2C enabled? (`sudo raspi-config nonint do_i2c 0`, then reboot)"
    if not found:
        return ("Nothing answered on the bus. Check the sensor's wiring and power (3V3, GND, SDA, SCL), then run "
                f"`sudo i2cdetect -y {I2C_BUS_NUM}`.")
    listed = ", ".join(f"0x{a:02X}" for a in found)
    if DEVICE_ADDRESS not in found:
        return f"Devices answer at {listed} but not at 0x{DEVICE_ADDRESS:02X}. If one is the sensor, set I2C_ADDRESS in .env."
    return f"Something answers at 0x{DEVICE_ADDRESS:02X} but the sensor read failed. Check the wiring for loose contacts."


def report_sensor_open_failure(exc: OSError) -> None:
    """Log the reason once, then only every five minutes (the loop retries after 5 s, then waits longer each time, up to a minute)."""
    now = time.monotonic()
    if now - state.sensor_warn_at < 300:
        return
    state.sensor_warn_at = now
    log.error("Cannot open sensor at 0x%02X on I2C bus %s: %s. %s (retrying, at most a minute apart)",
              DEVICE_ADDRESS, I2C_BUS_NUM, exc, sensor_hint(exc))


def audio_snapshot(epoch: float):
    """The audio that was playing at `epoch` (a few ms of work), kept with an event so it can be classified later."""
    take = getattr(siren_detector, "snapshot_audio", None)  # an older siren_detector.py has no snapshot: events are then classified from the live buffer
    if take is None:
        return None
    try:
        return take(epoch)
    except Exception:
        log.exception("Audio snapshot failed")
        return None


def enqueue_event(event: dict) -> None:
    if EVENT_MODE == "episode":
        log.info("Noise event closed (%s): %.0f s, peak pair %.1f dBA / %.1f dBC (%s), %d one-second windows",
                 event.get("reason", "?"), event.get("duration", 0), event["dba"], event["dbc"], event["cls"], event.get("windows", 0))
    # Save the event first, before the (slow) siren check. A backlog in that check can then cost an event its label, never the
    # event: a row still without a label is uploaded as an ordinary event by resync_offline_records after RESYNC_MIN_AGE_SECONDS.
    if local_feed is not None:   # the spotter beside the meter sees it now, not after the upload
        local_feed.add_event(event["ts"], event["dba"], event["dbc"], event["cls"], event.get("duration"))
    event["row_id"] = log_exceedance(event["ts"], event["dba"], event["dbc"], False, event["cls"], None, None,
                                     clock_ok=event.get("clock_ok", True), mono=event.get("mono"),
                                     base_dba=event.get("base_dba"), base_dbc=event.get("base_dbc"),
                                     duration=event.get("duration"), lae=event.get("lae"), lce=event.get("lce"))
    try:
        exceedance_queue.put_nowait(event)
    except queue.Full:
        if event["row_id"]:
            log.error("Siren-check queue full: the event at %s is saved without a siren check (row %s) and will upload as it is",
                      event["ts"], event["row_id"])
        else:
            log.error("Exceedance queue full and the event could not be saved; dropping event at %s", event["ts"])


def flush_open_event() -> None:
    """On shutdown, store the event that is still open so it is not lost (it uploads at the next start)."""
    gate = event_gate
    if gate is None:
        return
    try:
        synced, offset = clock.synced, mono_offset()
        for ep in gate.flush():
            log_exceedance(ep["ts"], ep["dba"], ep["dbc"], False, ep["cls"], None, None,
                           clock_ok=synced, mono=ep["epoch"] - offset,
                           base_dba=ep.get("base_dba"), base_dbc=ep.get("base_dbc"),
                           duration=ep.get("duration"), lae=ep.get("lae"), lce=ep.get("lce"))
            log.info("Stored the noise event that was still open at shutdown (%.0f s, %.1f dBA / %.1f dBC)", ep.get("duration", 0), ep["dba"], ep["dbc"])
    except Exception:
        log.exception("Could not store the open noise event at shutdown")
    if PASS_LOG and clock.synced:
        try:
            log_pass(pass_tracker.flush())
        except Exception:
            log.exception("Could not store the pass in progress at shutdown")
    if MINUTE_SUMMARIES:
        try:
            log_minute(minute_agg.flush())   # the partial minute (n tells how much of it was measured)
        except Exception:
            log.exception("Could not store the minute in progress at shutdown")


class SensorPower:
    """Switches the sound sensor off and on through GPIO pins (SENSOR_POWER_GPIO, optionally SENSOR_BUS_EN_GPIO).

    Uses Raspberry Pi OS's `pinctrl` tool, so nothing extra is installed. Off sequence: disconnect the I2C buffer (EN low) so
    the Pi's pull-up resistors can't feed the sensor through its data pins, then cut its power. On: power, a moment to settle,
    reconnect the bus. Does nothing at all when SENSOR_POWER_GPIO is unset.
    """

    OFF_SECONDS = 3.0

    def __init__(self, power_gpio: int | None, en_gpio: int | None) -> None:
        self.power_gpio, self.en_gpio = power_gpio, en_gpio
        self.last_cycle = float("-inf")
        self.powered_at: float | None = None  # when the sensor was last switched on (None = not by us: it has been on since boot)
        self.expect_reset = False  # set by a power cycle: the next open should find the sensor reset (see SoundSensor.open)
        self.enabled = power_gpio is not None
        if self.enabled and not self._run("get", power_gpio):
            log.error("SENSOR_POWER_GPIO=%s is set, but the `pinctrl` tool didn't work, so the sensor can't be power-cycled. "
                      "On Raspberry Pi OS: sudo apt install raspi-utils", power_gpio)
            self.enabled = False

    @staticmethod
    def _run(*args) -> bool:
        try:
            return subprocess.run(["pinctrl", *[str(a) for a in args]], capture_output=True, timeout=5).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _drive(self, gpio: int | None, high: bool) -> None:
        if gpio is not None:
            self._run("set", gpio, "op", "dh" if high else "dl")

    def power_on(self) -> None:
        """At start-up: make sure the sensor is powered and its bus connected (the pins start as inputs after a boot)."""
        if not self.enabled:
            return
        self._drive(self.power_gpio, True)
        self.powered_at = time.monotonic()
        time.sleep(0.2)
        self._drive(self.en_gpio, True)
        log.info("Sensor power on GPIO %s%s", self.power_gpio,
                 f", I2C buffer enable on GPIO {self.en_gpio}" if self.en_gpio is not None else " (no I2C buffer enable pin set)")

    def settle_remaining(self) -> float:
        """Seconds still to wait before the sensor's readings can be trusted after we switched it on (0 if we didn't)."""
        if self.powered_at is None:
            return 0.0
        return max(0.0, self.powered_at + SENSOR_SETTLE_SECONDS - time.monotonic())

    def due(self) -> bool:
        return self.enabled and time.monotonic() - self.last_cycle >= SENSOR_POWER_CYCLE_MIN_GAP

    def cycle(self, why: str) -> None:
        self.last_cycle = time.monotonic()
        self._drive(self.en_gpio, False)
        self._drive(self.power_gpio, False)
        time.sleep(self.OFF_SECONDS)
        self._drive(self.power_gpio, True)
        self.powered_at = time.monotonic()
        self.expect_reset = True
        time.sleep(0.2)
        self._drive(self.en_gpio, True)
        time.sleep(0.3)
        state.power_cycles += 1
        log.warning("Power-cycled the sensor (%s); %d this run. %s", why, state.power_cycles, cpu_temp_note())


sensor_power = SensorPower(SENSOR_POWER_GPIO, SENSOR_BUS_EN_GPIO)


# --- service watchdog ---------------------------------------------------------------------------------------------------
# The Pi's hardware watchdog (setup.sh network) reboots a Pi that has frozen completely. This one covers the monitor itself:
# systemd (WatchdogSec in the unit) restarts it unless it hears "still fine" regularly. It only says so while the sensor
# loop is going round and every worker thread is alive, so a stuck loop or a thread that died with an error gets a restart
# instead of a meter that looks online but records nothing.
WORKER_THREADS = ("push", "exceedances", "device", "resync", "reports", "sensor")
FILER_THREADS = ("device", "reports")


def sd_notify(message: str) -> bool:
    """Send a message to systemd (no extra package needed). False if not running under systemd with a notify socket."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]  # abstract socket
    try:
        import socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(addr)
            sock.sendall(message.encode())
        return True
    except OSError:
        return False


def monitor_problem() -> str | None:
    """Why the monitor is not healthy, or None if it is."""
    if not state.threads_started:
        return None  # still starting up (loading the audio model can take a while on a small Pi)
    alive = {t.name for t in threading.enumerate() if t.is_alive()}
    reports_on = CLOUD_ENABLED and FILE_311  # the 311 listener exits on a local-only Pi and on a meter that doesn't file
    names = FILER_THREADS if IS_FILER else WORKER_THREADS
    expected = [n for n in names if reports_on or n != "reports"]
    dead = [name for name in expected if name not in alive]
    if dead:
        return f"worker thread(s) stopped: {', '.join(dead)}"
    if IS_FILER:
        return None  # no sensor loop on the filer
    stalled = time.monotonic() - state.sensor_beat
    if stalled > SENSOR_STALL_SECONDS:
        return f"sensor loop stuck for {stalled:.0f} s"
    return None


def load_last_restart() -> None:
    """The newest line of restarts.log (written just before a watchdog restart), sent with the alive message."""
    try:
        lines = [ln for ln in RESTART_LOG.read_text().splitlines() if ln.strip()]
    except OSError:
        return
    if lines:
        at, _, reason = lines[-1].partition(" ")
        state.last_restart = {"at": at, "reason": reason[:200]}
        log.info("Previous watchdog restart: %s (%s)", reason, at)


def service_watchdog() -> None:
    usec = int(os.environ.get("WATCHDOG_USEC", "0") or 0)
    if not usec:
        log.info("Service watchdog: not set in the systemd unit (run  bash setup.sh service  to add it)")
        return
    every = max(1.0, min(15.0, usec / 1e6 / 3))
    log.info("Service watchdog on: restarted if stuck for %.0f s", usec / 1e6)
    while True:
        problem = monitor_problem()
        if problem:
            log.error("Monitor unhealthy (%s): stopping the watchdog signal so systemd restarts it", problem)
            try:
                with RESTART_LOG.open("a") as fh:
                    fh.write(f"{iso_utc()} {problem}\n")
            except OSError:
                pass
            return  # no more "still fine": systemd kills and restarts the monitor within WatchdogSec
        sd_notify("WATCHDOG=1")
        time.sleep(every)


SENSOR_RETRY_FIRST_S = 5.0   # first wait before reconnecting to a failing sensor
SENSOR_RETRY_MAX_S = 10.0    # longest wait: 5 s, then 10 s between tries until a valid reading arrives. Was 60 s, which left
                             # meter-01 not even reading for ~85% of a bad spell, so it came back up to a minute late.


def cpu_temp_note() -> str:
    """'CPU 41.2 C' for sensor log lines: a rough stand-in for how warm the box is (meter-01's morning lockups, Oct 2026)."""
    t = _cpu_temp_c()
    return f"CPU {t:.1f} C" if t is not None else "CPU temp unknown"


def sensor_retry_wait(attempt: int) -> float:
    """Seconds to wait before reconnect number `attempt` (1, 2, 3...)."""
    # The exponent is capped: after about 1,000 failed reconnects (roughly 3 hours with no sensor) 2 ** n no longer fits in
    # a float, which killed the sensor thread with an OverflowError and made the watchdog restart the whole monitor.
    return min(SENSOR_RETRY_MAX_S, SENSOR_RETRY_FIRST_S * 2 ** min(30, max(0, attempt - 1)))


def sensor_loop() -> None:
    global event_gate
    sensor = SoundSensor(I2C_BUS_NUM, DEVICE_ADDRESS)
    sensor_power.power_on()
    event_gate = gate = make_event_gate()
    log.info("Event mode: %s", EVENT_MODE)
    failed_windows = 0
    reconnects = 0  # reconnects since the last valid reading. A failing sensor is NOT reset every second: each try waits longer.
    bad_from = None  # UTC time of the first failed second since the last valid reading (a spell, once it lasts 10 s)
    prev_offset = mono_offset()

    while True:
        state.sensor_beat = time.monotonic()
        if not sensor.is_open:
            if reconnects:
                time.sleep(sensor_retry_wait(reconnects))
                state.sensor_beat = time.monotonic()
            # Still bad after several reconnects: switch the sensor off and on (only if SENSOR_POWER_GPIO is set)
            if reconnects >= SENSOR_POWER_CYCLE_AFTER and sensor_power.due():
                sensor_power.cycle(f"no valid readings through {reconnects} reconnects")
                state.sensor_beat = time.monotonic()
            try:
                sensor.open()
                log.info("Sensor ready at 0x%02X on I2C bus %s", DEVICE_ADDRESS, I2C_BUS_NUM)
                state.sensor_warn_at = float("-inf")
            except OSError as exc:
                state.sensor_ok = False
                report_sensor_open_failure(exc)
                reconnects += 1
                state.sensor_last_fail = f"could not open: {exc}"[:120]
                state.sensor_bad_since = state.sensor_bad_since or bad_from or iso_utc()
                state.sensor_reconnects = reconnects
                continue

        window_start = time.monotonic()
        samples = []  # (dBA, dBC) pairs, each from a single I2C read
        zs = []       # dBZ of those same reads, where valid (research only: minute summaries and passes)
        bands = []    # one item per sample: the Oct's 27 band levels read right after it, or None (research only)
        pulse = []    # OCT_PULSE: (monotonic seconds, 40-200 Hz level) readings, about 40 a second while the sound is loud
        for i in range(SAMPLES_PER_WINDOW):
            reading = sensor.read_fast()
            if reading:
                samples.append(calibration.apply(reading))  # this meter's dBA/dBC correction (calibration.sql)
                # Bands only for readings loud enough to matter to a pass (a margin below the floors), so a quiet street never
                # pays for the extra I2C traffic. Not read twice in one refresh window: it is a different register page.
                bands.append(sensor.read_bands() if PASS_LOG and getattr(sensor, "bands_on", False) and pass_level(*samples[-1], EPISODE_HYSTERESIS_DB)
                             else None)
                z = calibration.apply_z(getattr(sensor, "last_z", None))
                if z is not None:
                    zs.append(z)
                # OCT_PULSE: for the rest of this quarter second, read the low bands about every 25 ms (only while loud enough for a pass)
                if OCT_PULSE and PASS_LOG and getattr(sensor, "bands_on", False) and pass_level(*samples[-1], EPISODE_HYSTERESIS_DB):
                    slot_end = window_start + 0.25 * (i + 1)
                    while True:
                        now_m = time.monotonic()
                        if now_m >= slot_end - 0.005:
                            break
                        level = sensor.read_pulse()
                        if level is not None:
                            pulse.append((now_m, round(level, 2)))
                        wait = min(slot_end, now_m + OCT_PULSE_STEP_S) - time.monotonic()
                        if wait > 0:
                            time.sleep(wait)
            delay = window_start + 0.25 * (i + 1) - time.monotonic()
            if delay > 0:
                time.sleep(delay)

        record = summarize_window(samples)
        if record is None:
            failed_windows += 1
            bad_from = bad_from or iso_utc(utc_now() - timedelta(seconds=time.monotonic() - window_start))   # the window's start
            state.sensor_last_fail = (getattr(sensor, "last_fail", None) or "no detail")[:120]
            if failed_windows == 1 or failed_windows % 60 == 0:
                log.warning("No valid sensor data (%s failed windows). Last read: %s. %s", failed_windows,
                            getattr(sensor, "last_fail", None) or "no detail", cpu_temp_note())
            if failed_windows >= 10:
                state.sensor_ok = False
                sensor.close()  # reopen on the next pass, after a wait that grows with each failed reconnect
                reconnects += 1
                failed_windows = 0  # the reopened sensor gets another 10 seconds to give a valid reading
                state.sensor_bad_since = state.sensor_bad_since or bad_from
                state.sensor_reconnects = reconnects
                log.warning("No valid sensor data for 10 s: reconnecting in %.0f s (attempt %d). If this repeats, check the "
                            "sensor's wires and the I2C speed (setup.sh step 2c).", sensor_retry_wait(reconnects), reconnects)
            continue
        if reconnects:
            log.info("Sensor recovered after %d reconnect(s). %s", reconnects, cpu_temp_note())
        if state.sensor_bad_since:
            state.sensor_last_spell = {"from": state.sensor_bad_since, "to": iso_utc(), "reconnects": reconnects}
            state.sensor_bad_since = None
        reconnects = 0
        state.sensor_reconnects = 0
        bad_from = None
        failed_windows = 0
        state.sensor_ok = True
        peak_dba, peak_dbc, event_class = record

        synced = clock.synced
        offset = mono_offset()
        # If the clock jumped since the last window (NTP just set it), every event this step closes began on the old clock.
        # A forward jump longer than a few seconds always closes an open event ("gap"), so no event spans the jump.
        event_offset = prev_offset if abs(offset - prev_offset) > 1.0 else offset
        prev_offset = offset
        now = utc_now()
        ts = iso_utc(now)
        state.latest = {"dBA": peak_dba, "dBC": peak_dbc, "timestamp": ts}
        if local_feed is not None:
            local_feed.set_reading(ts, peak_dba, peak_dbc, event_class)

        if MINUTE_SUMMARIES:
            if synced:
                log_minute(minute_agg.add(now.timestamp(), samples, event_class, zs))
            else:
                minute_agg.discard()  # no research row ever carries a time from before the clock was set
        leq = (energy_mean_db(a for a, _ in samples), energy_mean_db(c for _, c in samples))
        if PASS_LOG:
            if synced:
                try:
                    for row in pass_tracker.update(now.timestamp(), samples, event_class, leq, zs, bands, pulse, audio_snapshot):
                        log_pass(row)
                        if local_feed is not None and is_near_miss(row):   # the spotter beside the meter sees it as the pass closes
                            local_feed.add_near_miss(row["peak_at"], row["dba_at_max_dbc"], row["max_dbc"])
                except Exception:
                    log.exception("Pass log error")   # research only: never let it stop the sensor loop
            else:
                pass_tracker.reset()
        events, heartbeat = gate.step(ts, now.timestamp(), peak_dba, peak_dbc, event_class, time.monotonic(), audio_snapshot, leq=leq)
        for event in events:
            event["clock_ok"] = synced
            event["mono"] = event["epoch"] - event_offset
            enqueue_event(event)
        if local_feed is not None:
            tr = getattr(gate, "tracker", None)   # the episode tracker (absent in cooldown mode: no "in progress", closed events only)
            if tr is not None and tr.active and tr.best is not None:
                local_feed.set_open(tr.start_epoch, tr.best["cls"], tr.best["dba"], tr.best["dbc"])
            else:
                local_feed.set_open(None)
        if heartbeat and synced:  # routine readings are expendable: skip them until the clock is right
            enqueue_push(dba=peak_dba, dbc=peak_dbc, ts=ts, is_siren=False, event_class=None)


# =============================================================================
# TRAINING CAPTURE (AUDIO_CAPTURE=1): numbers describing an event's sound, never the sound
# =============================================================================
capture_lock = threading.Lock()
capture_uploads = threading.BoundedSemaphore(4)  # at most four uploads in flight, so a dead network cannot pile up threads


def capture_file() -> Path:
    return AUDIO_CAPTURE_FILE or (BASE_DIR / "audio_samples.jsonl")


# =============================================================================
# PASS SOUND CAPTURE (AUDIO_PASS_CAPTURE=1): research, every pass, local file only
# =============================================================================
# Why: AUDIO_CAPTURE keeps sound numbers only for events, and most modified-exhaust passes are below the event limits. This keeps
# numbers for every pass the pass tracker records: the audio that ended at the pass's loudest-dBC reading goes through
# siren_detector.low_frequency_fingerprint (a 2 Hz spectrum from 20 to 250 Hz, the strongest low line every 0.5 s, low/mid/high level
# tracks every 0.1 s, third-octave bands) and siren_detector.pulsing (flutter of the loudness, 2-125 Hz). Never the audio, none of the sound-model numbers, never uploaded: one line per pass in
# pass_sound.jsonl next to this file (delete it when done). The work runs on its own thread so the sensor loop never waits for it.
pass_sound_queue: queue.Queue = queue.Queue(maxsize=20)
pass_sound_lock = threading.Lock()
pass_sound_count = None   # lines in the file, counted once


def pass_sound_file() -> Path:
    return AUDIO_PASS_CAPTURE_FILE or (BASE_DIR / "pass_sound.jsonl")


def build_pass_sound(row: dict, audio, station_id: str | None) -> dict | None:
    """One line for pass_sound.jsonl: the pass's own numbers beside the sound numbers, or None when the audio is too short."""
    import siren_detector as sdm
    fp = sdm.low_frequency_fingerprint(audio)
    if not fp:
        return None
    return {"station_id": station_id or "unassigned", "start_at": row["start_at"], "peak_at": row["peak_at"],
            "max_dba": row["max_dba"], "max_dbc": row["max_dbc"], "dba_at_max_dbc": row["dba_at_max_dbc"],
            "duration_s": row["duration_s"], "is_event": row["is_event"], "lowfreq": fp,
            "pulsing": sdm.pulsing(audio) if hasattr(sdm, "pulsing") else None}   # None: under 2 s of audio, or an older siren_detector.py


def write_pass_sound(row: dict, audio) -> bool:
    """Work out and append one line. Never raises."""
    global pass_sound_count
    try:
        line = build_pass_sound(row, audio, state.station_id)
        if line is None:
            return False
        with pass_sound_lock:
            path = pass_sound_file()
            if pass_sound_count is None:
                pass_sound_count = sum(1 for _ in path.open("rb")) if path.exists() else 0
            if pass_sound_count >= AUDIO_PASS_CAPTURE_MAX:
                warn_throttled("pass-sound-full", "Pass sound capture is full (%d passes in %s); not saving more. Turn AUDIO_PASS_CAPTURE off, "
                               "or raise AUDIO_PASS_CAPTURE_MAX.", pass_sound_count, path.name, every=3600)
                return False
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(line, separators=(",", ":")) + "\n")
            pass_sound_count += 1
        return True
    except Exception:
        log.exception("Pass sound capture failed (the pass itself was logged normally)")
        return False


def capture_pass_sound(row: dict, audio) -> None:
    """Called by the pass tracker when a pass closes. Hands the work to the capture thread; drops it if that thread is behind."""
    try:
        pass_sound_queue.put_nowait((dict(row), audio))
    except queue.Full:
        warn_throttled("pass-sound-busy", "Pass sound capture is behind; skipping a pass", every=600)


def pass_sound_worker() -> None:
    while True:
        row, audio = pass_sound_queue.get()
        try:
            write_pass_sound(row, audio)
        finally:
            pass_sound_queue.task_done()


def build_audio_sample(event: dict, result: dict | None, station_id: str | None) -> dict | None:
    """The row for the audio_samples table, or None when there is nothing to capture."""
    cap = (result or {}).get("capture")
    if not cap:
        return None
    return {
        "station_id": station_id or "unassigned",
        "event_ts": normalize_ts(event["ts"]),
        "dba": round(event["dba"], 2),
        "dbc": round(event["dbc"], 2),
        "event_class": event.get("cls"),
        "feature_kind": cap["feature_kind"],
        "feature_dim": cap["feature_dim"],
        "features": {"v": cap.get("v", 1), "frames": cap.get("frames"), "data": cap["features"], "scales": cap["scales"],
                     "lowfreq": cap.get("lowfreq")},   # the low-frequency fingerprint (version 2 captures); numbers only
        "bands_db": cap.get("bands_db"),
        "rms_dbfs": cap.get("rms_dbfs"),
        "peak": cap.get("peak"),
        "clip_frac": cap.get("clip_frac"),
        "audio_group": cap.get("audio_group"),
        "peak_scores": cap.get("peak_scores"),
    }


def _upload_audio_sample(row: dict) -> None:
    try:
        if not (CLOUD_ENABLED and state.station_id) or time.monotonic() < state.capture_retry_at:
            return  # unassigned Pi, or the table is missing: the local file still has it
        res = sb.rpc("device_push_audio_sample", p_row=row, timeout=10)
        if not res.ok:
            if res.status_code in (400, 404):  # the table is not there yet (audio_samples.sql)
                state.capture_retry_at = time.monotonic() + 600
                warn_throttled("capture-table", "audio_samples upload HTTP %s (run audio_samples.sql in Supabase); samples stay in %s",
                               res.status_code, capture_file().name, every=600)
            else:
                warn_throttled(f"capture-{res.status_code}", "audio_samples upload HTTP %s: %s", res.status_code, res.text[:160])
    except Exception as exc:  # never raises into the event worker
        warn_throttled("capture-net", "audio_samples upload failed: %s", exc)
    finally:
        capture_uploads.release()


def record_audio_sample(event: dict, result: dict | None) -> bool:
    """Keep one sample: append it to a local file (backup) and upload it in the background. Never raises, never blocks."""
    if not AUDIO_CAPTURE:
        return False
    try:
        row = build_audio_sample(event, result, state.station_id)
        if row is None:
            return False
        with capture_lock:
            path = capture_file()
            if state.capture_count is None:
                state.capture_count = sum(1 for _ in path.open("rb")) if path.exists() else 0
            if state.capture_count >= AUDIO_CAPTURE_MAX:
                if not state.capture_full_warned:
                    state.capture_full_warned = True
                    log.warning("Training capture is full (%d samples in %s); not saving more. Turn AUDIO_CAPTURE off, or raise AUDIO_CAPTURE_MAX.",
                                state.capture_count, path.name)
                return False
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            state.capture_count += 1
        if capture_uploads.acquire(blocking=False):
            threading.Thread(target=_upload_audio_sample, args=(row,), daemon=True).start()
        return True
    except Exception:
        log.exception("Training capture failed (the event itself was logged normally)")
        return False


def init_siren_detector() -> None:
    global siren_detector
    try:
        from siren_detector import SirenDetector

        model_path = str(BASE_DIR / "yamnet.tflite")
        if AUDIO_CAPTURE:
            try:
                siren_detector = SirenDetector(model_path=model_path, capture_features=True)
                log.warning("AUDIO_CAPTURE is ON: saving numbers that describe each event's sound (not the audio) to %s and to the audio_samples table.", capture_file().name)
            except TypeError:  # an older siren_detector.py that knows nothing of capture: keep classifying, without it
                log.warning("AUDIO_CAPTURE=1 but siren_detector.py on this Pi is an older version without capture support. "
                            "Copy the new siren_detector.py next to main.py and restart. Classification continues, capture is OFF.")
                siren_detector = SirenDetector(model_path=model_path)
        else:  # the common case: never pass anything an older siren_detector.py might not accept
            siren_detector = SirenDetector(model_path=model_path)
        if not siren_detector.model_loaded:
            log.warning("YAMNet model not loaded; siren filtering disabled")
        if AUDIO_PASS_CAPTURE:
            if siren_detector.model_loaded and hasattr(siren_detector, "snapshot_audio"):
                threading.Thread(target=pass_sound_worker, daemon=True, name="pass-sound").start()
                pass_tracker.capture = capture_pass_sound
                log.warning("AUDIO_PASS_CAPTURE is ON: saving numbers that describe each pass's sound (not the audio) to %s, on this Pi only.",
                            pass_sound_file().name)
            else:
                log.warning("AUDIO_PASS_CAPTURE=1 but the sound model is not ready (or siren_detector.py is an older version): capture is OFF.")
        if os.getenv("SAVE_CLIPS", "0") == "1":
            log.warning("SAVE_CLIPS is set in .env, but saving audio clips was removed: no audio is recorded or saved. You can delete that line.")
    except Exception:
        log.exception("Siren detector failed to initialise; siren filtering disabled")
        siren_detector = None


def exceedance_worker() -> None:
    """Runs the (slow) siren classifier off the sensor thread, then logs and uploads the event."""
    while True:
        event = exceedance_queue.get()
        try:
            is_siren = False
            audio_group = audio_labels = None
            result = None
            if siren_detector is not None:
                try:
                    # classify the 3 s of audio that ended when the event happened
                    kwargs = {"target_timestamp": event["epoch"]}
                    if event.get("audio") is not None:  # only ever passed when there is a snapshot, so an older siren_detector.py still works
                        kwargs["audio"] = event["audio"]
                    result = siren_detector.classify(**kwargs)
                    if result:
                        is_siren = bool(result["is_siren"])
                        audio_group = result.get("audio_group")
                        labels = result.get("labels")
                        audio_labels = json.dumps(labels, separators=(",", ":")) if labels else None
                except Exception:
                    log.exception("Siren classification failed")

            if is_siren and local_feed is not None:
                local_feed.mark_siren(event["ts"])
            clock_ok = event.get("clock_ok", True)
            row_id = event.get("row_id")      # saved when the event closed (enqueue_event); this adds the siren check to that row
            if row_id:
                label_exceedance(row_id, is_siren, audio_group, audio_labels)   # if this fails the event is still saved, just unlabelled
            else:                             # the early save failed: try once more, with the label
                row_id = log_exceedance(event["ts"], event["dba"], event["dbc"], is_siren, event["cls"],
                                        audio_group, audio_labels, clock_ok=clock_ok, mono=event.get("mono"),
                                        base_dba=event.get("base_dba"), base_dbc=event.get("base_dbc"),
                                        duration=event.get("duration"), lae=event.get("lae"), lce=event.get("lce"))
            record_audio_sample(event, result if siren_detector is not None else None)
            if clock_ok:  # otherwise it waits in SQLite; the resync thread uploads it once its time is corrected
                enqueue_push(
                    dba=event["dba"], dbc=event["dbc"], ts=event["ts"],
                    is_siren=is_siren, event_class=event["cls"], row_id=row_id,
                    audio_group=audio_group, audio_labels=audio_labels,
                    base_dba=event.get("base_dba"), base_dbc=event.get("base_dbc"),
                    duration=event.get("duration"), lae=event.get("lae"), lce=event.get("lce"),
                )
            label = "siren" if is_siren else {"A": "dBA exceedance", "A_LF": "dBA + low-frequency", "LF": "low-frequency only"}[event["cls"]]
            base = event.get("base_dba")
            log.info("Logged %s: %.1f dBA / %.1f dBC (delta %+.1f), dBA rise %s, audio: %s",
                     label, event["dba"], event["dbc"], event["dbc"] - event["dba"],
                     f"{event['dba'] - base:+.1f}" if base is not None else "n/a", audio_group or "n/a")
        except Exception:
            log.exception("Exceedance worker error")
        finally:
            exceedance_queue.task_done()


# =============================================================================
# ENTRY POINT
# =============================================================================
def start_thread(target, name: str) -> None:
    threading.Thread(target=target, name=name, daemon=True).start()


def filer_main() -> None:
    """ROLE=filer: no sensor, microphone or local records; only the alive message and every station's 311 queue."""
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
    log.info("ROLE=filer: this Pi files the queued 311 reports of every station (no sensor, no microphone)")
    if not CLOUD_ENABLED:
        log.error("The filer needs SUPABASE_URL, SUPABASE_KEY and DEVICE_TOKEN in .env (issue_filer_token, then ./setup.sh token)")
    if submit_daily_summary_report is None:
        log.error("denver_311.py or Playwright is missing: reports will be marked failed. Run setup.sh with ROLE=filer.")
    load_last_restart()
    start_thread(service_watchdog, "watchdog")
    start_thread(device_loop, "device")
    start_thread(report_listener, "reports")
    state.threads_started = True
    while True:
        time.sleep(3600)


def main() -> None:
    if IS_FILER:
        return filer_main()

    def _stop(signum, frame):
        flush_open_event()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _stop)  # clean stop under systemd
    if not CLOUD_ENABLED:
        missing = [n for n, v in (("SUPABASE_URL", SUPABASE_URL), ("SUPABASE_KEY", SUPABASE_KEY), ("DEVICE_TOKEN", DEVICE_TOKEN)) if not v]
        log.warning("%s missing from .env: running local-only, events are kept on this Pi and uploaded once it is set "
                    "(run ./setup.sh token)", ", ".join(missing))
    elif SUPABASE_KEY.startswith("sb_secret_"):
        log.warning("SUPABASE_KEY looks like the SECRET key. This Pi only needs the public (publishable) key plus its DEVICE_TOKEN: "
                    "run ./setup.sh token to switch, so the secret key is not stored on the Pi.")
    elif SUPABASE_KEY.startswith("mhnd_"):
        log.error("SUPABASE_KEY is a DEVICE TOKEN (mhnd_...), not the public key, so the database refuses every request (HTTP 401). "
                  "Fix: bash setup.sh token, and press Enter at the token question to keep the saved token.")

    load_last_restart()
    start_thread(service_watchdog, "watchdog")  # first, so a slow start-up is not mistaken for a hang
    init_db()
    init_siren_detector()
    if LOCAL_FEED_PORT:
        try:
            import local_feed as lf
            global local_feed
            feed = lf.LocalFeed()
            if lf.start(feed, LOCAL_FEED_PORT, lambda: state.station_id, BASE_DIR / "spotter.html"):
                local_feed = feed
        except Exception:
            log.exception("Local feed could not start; the meter carries on without it")

    state.sensor_beat = time.monotonic()  # start-up time (the audio model load) doesn't count as the sensor loop being stuck
    start_thread(push_worker, "push")
    start_thread(exceedance_worker, "exceedances")
    start_thread(device_loop, "device")
    start_thread(resync_offline_records, "resync")
    if MINUTE_SUMMARIES:
        start_thread(minute_uploader, "minutes")
    if PASS_LOG:
        start_thread(pass_uploader, "passes")
    start_thread(report_listener, "reports")
    start_thread(sensor_loop, "sensor")
    state.threads_started = True

    while True:  # the work is done by the threads above; this thread only keeps the program alive
        time.sleep(3600)


if __name__ == "__main__":
    main()
