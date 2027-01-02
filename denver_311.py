"""Files a Denver 311 "Report an Issue" case by driving the city's web form with Playwright.

I could not find a public API for creating Denver 311 cases, so this automates the web form.
The form can change without notice, so the script:
  * says which step failed (and saves a screenshot) instead of raising a bare exception;
  * never retries after "Submit Case" is clicked, because a retry could create a duplicate case;
  * calls `before_submit()` just before that click (main.py records the report as 'submitting'), and does not click
    if that fails, so a crash or power cut mid-submission can never lead to the same case being filed again;
  * returns one of three outcomes: 'completed', 'failed' (nothing was sent: safe to try again) or 'unconfirmed'
    (Submit was clicked but success was not seen: the case may exist, so check before filing again);
  * can stop before submitting (DENVER_311_MODE=review) so a person can check the filled-in form;
  * refuses to file without an address rather than falling back to some default location;
  * files ONLY at the station's public report location (stations.report_location: a hand-picked intersection 2-3 blocks
    from the monitor, on the same street) and describes the stretch of street (stations.segment). It refuses to file for a
    station without one, so the host's address is never used, not even rounded to a block.

Environment (all optional)
    DENVER_311_URL          the "new report" page
    DENVER_311_MODE         submit (default) | review  (fill the form, screenshot it, do not submit)
    DENVER_311_SUBCATEGORY  start of the item to pick in the "Additional information required" list that follows the
                            non-emergency notice (default "Question or Concern for", i.e. "Question or Concern for
                            police to review at a later date and time")
    REPORTER_FIRST_NAME, REPORTER_LAST_NAME, REPORTER_EMAIL
                            who the city can follow up with (default: Mile High Noise Project,
                            contact@milehighnoiseproject.org)
    REPORTER_PHONE          left blank unless set; no phone number is entered by default
    EVIDENCE_URL            link to the data and method, included in the report text
    PURPOSE_NOTE            the sentence saying what the readings are for
                            (default: "designed to IEC 61672 Class 2 guidelines, A- and C-weighted")
    SENSOR_DISTANCE_FT      distance from the sensor to the center of the travel lane (default 50)
    STATION_TZ              time zone for "so far today" in the report (default America/Denver)
    MUFFLER_LAW_NOTE        the sentence citing the state muffler statute (always in the report)
    ORDINANCE_NOTE          the sentence citing Denver's vehicle equipment rule (muffler); left out on a busy day if it won't fit
    REPORT_DIR              where screenshots go (default static/reports)

Try it without filing anything:
    python denver_311.py --address "1250 Federal Blvd, Denver, CO 80211" --corridor "Federal Blvd" --segment "W 32nd Ave to W 38th Ave"
(review mode is the default: it fills in every page and stops before Submit Case)

Form steps (Oct 2026): guest -> "Police: Non-emergency" -> Next -> "I agree, Continue" on the 9-1-1 notice ->
"Question or Concern for police to review at a later date and time" -> description (under 500 characters) -> address
(pick the matching suggestion) -> contact details -> Review and Submit.
"""
from __future__ import annotations

import logging
import math
import os
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

log = logging.getLogger("denver311")

DENVER_311_URL = os.getenv(
    "DENVER_311_URL", "https://www.denvergov.org/Online-Services-Hub/Report-an-Issue/issue/new-report"
)
DEFAULT_MODE = os.getenv("DENVER_311_MODE", "submit").strip().lower()
SUBCATEGORY_TEXT = os.getenv("DENVER_311_SUBCATEGORY", "Question or Concern for")
REPORT_DIR = Path(os.getenv("REPORT_DIR", "static/reports"))
STATION_TZ = ZoneInfo(os.getenv("STATION_TZ", "America/Denver"))

# Contact details entered on the form: the project, so the city has a real address to follow up with.
# No phone number unless REPORTER_PHONE is set.
REPORTER = {
    "first": os.getenv("REPORTER_FIRST_NAME", "Mile High Noise"),
    "last": os.getenv("REPORTER_LAST_NAME", "Project"),
    "email": os.getenv("REPORTER_EMAIL", "contact@milehighnoiseproject.org"),
    "phone": os.getenv("REPORTER_PHONE", "").strip(),
}

EVIDENCE_URL = os.getenv("EVIDENCE_URL", "https://milehighnoiseproject.org/")
PURPOSE_NOTE = os.getenv(
    "PURPOSE_NOTE",
    "Please send enforcement here at these times.",
)
# Denver removed its vehicle decibel limit (D.R.M.C. sec. 36-8, Table B, 82 dB(A) at 25 ft) in Council Bill 25-0044
# (Feb 2025), so the report compares readings with New York City's noise-camera level instead: 85 dB(A) at 50 ft.
NYC_LIMIT_DBA = 85
NYC_TEST_DISTANCE_FT = 50
DEFAULT_LIMIT_DBA = float(os.getenv("DECIBEL_THRESHOLD", 85.0))
# How far the sensor is from the center of the travel lane. Decibel comparisons depend on measurement
# distance, so this belongs in the report. Confirm it for each station.
SENSOR_DISTANCE_FT = float(os.getenv("SENSOR_DISTANCE_FT", 50))
# Denver Revised Municipal Code sec. 54-74 (mufflers): requires one that prevents excessive or unusually loud noise, and
# bans selling or installing parts that make it so. No decibel number. (36-8(b) only asks for a muffler in good working order.)
# Confirm against Municode and update here (or set ORDINANCE_NOTE) if the code changes.
# Nov 23 2026: the state statute is now always in the report (it used to be the first sentence cut to fit Denver's box), and
# Denver's rule is the sentence dropped on a busy day, after the New York comparison.
MUFFLER_LAW_NOTE = os.getenv("MUFFLER_LAW_NOTE", "Louder-than-stock mufflers are illegal (C.R.S. 42-4-225).")
ORDINANCE_NOTE = os.getenv("ORDINANCE_NOTE", "Denver bans excessively loud mufflers (D.R.M.C. 54-74).")
DEFAULT_LF_DELTA = float(os.getenv("LF_DELTA_THRESHOLD", 15.0))

STEP_TIMEOUT_MS = 15_000
# Denver's description box holds 500 characters ("Must be shorter than 500 characters"); keep a small margin.
MAX_DESCRIPTION_CHARS = 495


# ----------------------------------------------------------------- report text --

# ------------------------------------------------------------- report location --

_STREET_WORDS = {
    "boulevard": "blvd", "avenue": "ave", "street": "st", "drive": "dr", "road": "rd", "place": "pl",
    "parkway": "pkwy", "court": "ct", "lane": "ln", "circle": "cir", "highway": "hwy", "way": "way",
    "north": "n", "south": "s", "east": "e", "west": "w",
}


def _norm(text: str) -> list[str]:
    """Lower-case words with common street abbreviations unified, so "Federal Boulevard" matches "Federal Blvd"."""
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [_STREET_WORDS.get(w, w) for w in words]


def block_location(address: str, override: str | None = None):
    """(form_address, description) for the report: the hundred block of `address`, never the exact house.

    "1250 Federal Blvd, Denver, CO 80211" -> ("1200 Federal Blvd, Denver, CO 80211", "1200 block of Federal Blvd").
    `override` (a station's own report location, e.g. "W 32nd Ave & Federal Blvd") is used as given.
    Returns (None, None) when there is no usable address."""
    if override and override.strip():
        text = override.strip()
        return text, text.split(",")[0].strip()
    if not address or not address.strip():
        return None, None
    m = re.match(r"\s*(\d+)(?:-\d+)?\s+(.*)", address)
    if not m:  # no house number (an intersection, say): nothing to hide
        return address.strip(), address.split(",")[0].strip()
    block = max(1, int(m.group(1)) // 100 * 100)
    rest = m.group(2).strip()
    street = rest.split(",")[0].strip()
    return f"{block} {rest}", (f"{block} block of {street}" if block >= 100 else f"first block of {street}")


# ----------------------------------------------------------------- report text --

def stretch_phrase(corridor, segment):
    """'Federal Blvd (W 32nd Ave to W 38th Ave)' from corridor 'Federal Blvd' and segment 'W 32nd Ave to W 38th Ave'.
    (Before Nov 23 2026: 'Federal Blvd between W 32nd Ave and W 38th Ave'; the shorter form leaves room in Denver's 500-character box.)"""
    corridor, segment = (corridor or "").strip(), (segment or "").strip()
    if not corridor or not segment:
        return None
    ends = re.split(r"\s+(?:to|-|\u2013|and)\s+", segment, maxsplit=1)
    return f"{corridor} ({ends[0]} to {ends[1]})" if len(ends) == 2 else f"{corridor} ({segment})"


def _day_phrase(summary_date: str) -> str:
    """'Oct 8, 2026 (as of 2:15 PM)' for today, 'Oct 7, 2026' for an earlier day."""
    now = datetime.now(STATION_TZ)
    try:
        day = datetime.strptime(summary_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return str(summary_date)
    text = f"{day:%b} {day.day}, {day.year}"
    if day.date() == now.date():
        text += f" (as of {now:%I:%M %p}".replace(" 0", " ") + ")"
    return text


def _short_hour(window: str) -> str:
    """'10:00 PM - 11:00 PM' -> '10-11 PM'; '11:00 AM - 12:00 PM' -> '11 AM-12 PM'; anything else is left as given."""
    m = re.fullmatch(r"\s*(\d{1,2})(?::00)?\s*([AP]M)\s*[-\u2013]\s*(\d{1,2})(?::00)?\s*([AP]M)\s*", str(window or ""), re.I)
    if not m:
        return str(window)
    h1, p1, h2, p2 = m.group(1), m.group(2).upper(), m.group(3), m.group(4).upper()
    return f"{h1}-{h2} {p2}" if p1 == p2 else f"{h1} {p1}-{h2} {p2}"


def build_summary_description(
    *, summary_date, address, station_name=None, total_count=0, lf_count=0, peak_db=None,
    peak_window=None, limit_dba=DEFAULT_LIMIT_DBA, lf_delta=DEFAULT_LF_DELTA,
    distance_ft=SENSOR_DISTANCE_FT, location_desc=None, lf_floor=None,
) -> str:
    """Plain statements of what was measured, with the ordinance limit quoted for reference.
    `location_desc` is the stretch (or block) the report describes; the exact address is never used.
    Denver's box holds under 500 characters, so the wording is tight and the extra sentences are optional."""
    where = location_desc or block_location(address)[1] or "Denver"
    where = f"the {where}" if "block of" in where else where
    near = "on" if re.search(r"\(.+\)$", where) else "near"   # a stretch of street ("Federal Blvd (W 32nd Ave to ...)"): on it
    # The report names the kind of thing counted: every vehicle is extremely loud, in one of two ways (intense roar: at or above the
    # dBA limit; intense rumble: deep bass under it). A single kind reads as one sentence, two kinds as "N extremely loud vehicles: A ... and B ...".
    peak_note = ""
    if peak_db:
        peak_note = f" (peak {peak_db:.1f}" + (f", busiest {_short_hour(peak_window)})" if peak_window else ")")
    elif peak_window:
        peak_note = f" (busiest {_short_hour(peak_window)})"
    floor = lf_floor if lf_floor is not None else limit_dba    # the least dBC a rumble needs (the Pi's LF_FLOOR_DB)
    rumble_note = f"(dBC {floor:g}+, >{lf_delta:g} dB over dBA)"
    n_all = total_count + lf_count
    findings = []
    if n_all:
        passes = f"{n_all} extremely loud vehicle{'s' if n_all != 1 else ''}"
        if total_count and lf_count:
            findings.append(f"{passes}: {total_count} at {limit_dba:g}+ dBA{peak_note} and "
                            f"{lf_count} intense rumble{'s' if lf_count != 1 else ''} {rumble_note}")
        elif total_count:
            findings.append(f"{passes} at {limit_dba:g}+ dBA{peak_note}")
        else:
            findings.append(f"{passes}, all intense rumbles {rumble_note}")
    # (text, required): optional sentences are dropped, last first, if the report would be too long.
    parts = [
        (f"Excessive vehicle noise {near} {where}, Denver, {_day_phrase(summary_date)}.", True),
        (f"A Mile High Noise Project monitor {distance_ft:g} ft from the lane center logged "
         + " and ".join(findings) + ".", bool(findings)),
        (MUFFLER_LAW_NOTE, True) if MUFFLER_LAW_NOTE else None,
        (ORDINANCE_NOTE, False) if ORDINANCE_NOTE else None,            # dropped second, on a busy day
        (PURPOSE_NOTE, True) if PURPOSE_NOTE else None,
        (f"Data: {EVIDENCE_URL}", True) if EVIDENCE_URL else None,
        # Kept when it fits (a short day's report), dropped first otherwise. (Nov 23 2026: the device description was removed.)
        (comparison_sentence(limit_dba, distance_ft), False) if total_count else None,
    ]
    return _fit([p for p in parts if p and p[0]])


def equivalent_at_nyc_distance(level_dba: float, distance_ft: float):
    """What `level_dba` measured at `distance_ft` is at New York City's 50 ft test distance, as a (low, high) estimate.
    Sound falls 3 dB (a long line of traffic) to 6 dB (one vehicle) per doubling of distance."""
    r = distance_ft / NYC_TEST_DISTANCE_FT
    a, b = level_dba + 10 * math.log10(r), level_dba + 20 * math.log10(r)
    return round(min(a, b)), round(max(a, b))


def comparison_sentence(level_dba: float, distance_ft: float) -> str:
    """How the threshold compares with New York City's noise cameras (85 dB(A) at 50 ft)."""
    lo, hi = equivalent_at_nyc_distance(level_dba, distance_ft)
    if lo == hi == round(level_dba) and lo >= NYC_LIMIT_DBA:
        return f"New York City's noise cameras ticket vehicles at {NYC_LIMIT_DBA} dB(A) at {NYC_TEST_DISTANCE_FT} ft."
    rng = f"{lo}" if lo == hi else f"{lo}-{hi}"
    relation = "above" if lo > NYC_LIMIT_DBA else "at or above" if lo == NYC_LIMIT_DBA else "around" if hi >= NYC_LIMIT_DBA else "below"
    return (f"Measured at {distance_ft:g} ft, {level_dba:g} dBA is roughly {rng} dBA at {NYC_TEST_DISTANCE_FT} ft, {relation} "
            f"the {NYC_LIMIT_DBA} dB(A) New York City's noise cameras ticket at.")


def _fit(parts) -> str:
    """Join the sentences, dropping optional ones (last first) until the text fits the form.
    Only if the required sentences alone are too long is the text cut, so the link is rarely lost."""
    parts = list(parts)
    while len(" ".join(t for t, _ in parts)) > MAX_DESCRIPTION_CHARS:
        optional = [i for i, (_, required) in enumerate(parts) if not required]
        if not optional:
            break
        dropped = parts.pop(optional[-1])
        log.info("Report text too long; left out: %s", dropped[0][:60])
    return _limit(" ".join(t for t, _ in parts))


def _limit(text: str) -> str:
    """Last resort when even the required sentences don't fit: cut the text before the data link, never the link itself."""
    if len(text) <= MAX_DESCRIPTION_CHARS:
        return text
    log.warning("Report text is %d characters; truncating to %d", len(text), MAX_DESCRIPTION_CHARS)
    tail = f" Data: {EVIDENCE_URL}" if EVIDENCE_URL and text.endswith(f"Data: {EVIDENCE_URL}") else ""
    body = text[: len(text) - len(tail)]
    return body[: MAX_DESCRIPTION_CHARS - len(tail) - 3].rstrip() + "..." + tail


# Labelled confirmation numbers such as "Case number: 11841366" or "Your ticket # is 1234567". (Denver's own cases are 8 digits, e.g. the
# "Denver Case 11841366 Update." email of Nov 6; the review page calls the report a "ticket", so the confirmation may too.)
_CASE_RE = re.compile(
    r"(?:case|ticket|request|reference|confirmation|service request)\s*(?:number|no\.?|#|id)?\s*(?:is\s*)?[:#]?\s*"
    r"([A-Z0-9][A-Z0-9-]{4,})",
    re.IGNORECASE,
)


def find_case_number(page_text: str) -> str | None:
    for match in _CASE_RE.finditer(page_text or ""):
        candidate = match.group(1).strip("-")
        if any(ch.isdigit() for ch in candidate):  # "submitted" is not a case number
            return candidate
    return None


_SAVED_CASE_RE = re.compile(r"^Submitted\. Case ([A-Z0-9][A-Z0-9-]*)\.", re.IGNORECASE)


def case_number_in(message: str | None) -> str | None:
    """The case number from a COMPLETED message written by _file_report ("Submitted. Case 25-0012345. Screenshot: ..."), or None."""
    match = _SAVED_CASE_RE.match(message or "")
    return match.group(1) if match else None


# ------------------------------------------------------------------ the form ----

def _short(exc: Exception) -> str:
    lines = str(exc).strip().splitlines()
    return (lines[0] if lines else exc.__class__.__name__)[:200]


def _screenshot(page, name: str) -> str | None:
    try:
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        path = REPORT_DIR / f"{name}.png"
        page.screenshot(path=str(path), full_page=True)
        return str(path)
    except Exception:
        return None


CONFIRM_WAIT_MS = 30_000   # how long to wait for the confirmation page after Submit Case (tests shorten it)
COMPLETED, FAILED, UNCONFIRMED = "completed", "failed", "unconfirmed"


def _suggestion_clues(page, number, word) -> str:
    """For a failure message: which elements on the page hold the house number and the street, and are they visible?
    (The 311 address list has changed its markup before; this tells us what it is now, without a screenshot.) Never raises."""
    js = """([n, w]) => {
        const out = [];
        for (const el of document.querySelectorAll('body *')) {
            if (['SCRIPT', 'STYLE', 'INPUT', 'TEXTAREA'].includes(el.tagName)) continue;
            const has = e => { const t = (e.textContent || '').toLowerCase(); return t.includes(n) && t.includes(w); };
            if (!has(el) || [...el.children].some(has)) continue;
            const r = el.getBoundingClientRect();
            const cls = typeof el.className === 'string' && el.className.trim() ? '.' + el.className.trim().split(/\\s+/)[0] : '';
            const role = el.getAttribute('role') ? '[' + el.getAttribute('role') + ']' : '';
            const par = el.parentElement ? el.parentElement.tagName.toLowerCase() + (el.parentElement.id ? '#' + el.parentElement.id : '') : '';
            out.push(el.tagName.toLowerCase() + cls + role + (r.width && r.height ? '' : ' hidden') + '<' + par);
            if (out.length >= 3) break;
        }
        return out.join('; ') || 'no element has the number and street';
    }"""
    try:
        return str(page.evaluate(js, [str(number or "").lower(), str(word or "").lower()]))[:110]
    except Exception as exc:
        return f"(could not look: {_short(exc)})"[:110]


def _file_report(description: str, address: str | None, tag: str, mode: str | None = None, headed: bool = False,
                 before_submit=None):
    """Fill in and (unless mode == 'review') submit the form. Returns (ok, message, outcome).

    outcome is COMPLETED, FAILED (Submit was never clicked: safe to try again) or UNCONFIRMED (Submit was clicked
    but success was not seen: never retry automatically). `before_submit`, if given, is called right before the
    click; if it returns False or raises, the form is NOT submitted."""
    mode = (mode or DEFAULT_MODE).lower()
    if not address or not address.strip():
        return False, "No station address; refusing to file a report without a location.", FAILED
    if mode not in ("submit", "review"):
        return False, f"Unknown DENVER_311_MODE '{mode}' (use 'submit' or 'review').", FAILED
    if not REPORTER["email"] or REPORTER["email"].lower().endswith("@example.com"):
        return False, "No real contact email set (REPORTER_EMAIL); not filing.", FAILED

    street_match = re.search(r"\d+\s+([^,]+)", address)
    street_name = street_match.group(1).strip() if street_match else address.split(",")[0].strip()
    street_words = [w for w in _norm(street_name) if w not in ("n", "s", "e", "w")]
    number_match = re.match(r"\s*(\d+)", address)
    street_number = number_match.group(1) if number_match else None

    step = "start"
    clicked = False  # True from the moment Submit Case may have been clicked
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed, args=["--disable-dev-shm-usage"])
        context = browser.new_context(viewport={"width": 1280, "height": 900}, locale="en-US")
        page = context.new_page()
        page.set_default_timeout(STEP_TIMEOUT_MS)
        try:
            step = "open the form"
            page.goto(DENVER_311_URL, wait_until="domcontentloaded", timeout=30_000)

            step = "continue as guest"
            page.get_by_label("Click to continue as Guest").click()

            step = "choose Police: Non-emergency"
            page.get_by_role("radio", name=re.compile(r"Police: Non-emergency", re.IGNORECASE)).click()
            page.get_by_role("button", name="Next").click()

            # Page 1 of 2 extra: "Stop! In case of an Emergency call or text 9-1-1 ... I agree, Continue".
            step = "accept the non-emergency notice"
            try:
                agree = page.get_by_role("button", name=re.compile(r"I agree, Continue", re.IGNORECASE))
                agree.wait_for(state="visible", timeout=10_000)
                agree.click()
            except PlaywrightTimeout:
                log.info("No non-emergency notice appeared; continuing.")

            # Page 2 of 2 extra: "Additional information required" list. Only the chosen item is clicked; most other
            # items there end in "call 720-913-2000" and cannot be filed online.
            step = f"choose '{SUBCATEGORY_TEXT}' in the non-emergency type list"
            option = page.locator("ion-modal ion-item, [role='dialog'] ion-item, ion-item").filter(
                has_text=re.compile(re.escape(SUBCATEGORY_TEXT), re.IGNORECASE)
            ).first
            option.wait_for(state="visible", timeout=10_000)
            option.scroll_into_view_if_needed()
            option.click()

            step = "enter the description"
            description_box = page.get_by_role("textbox", name="Description")
            try:
                description_box.wait_for(state="visible", timeout=10_000)
            except PlaywrightTimeout:
                if re.search(r"720-913-2000|call or text|please call", page.inner_text("body"), re.IGNORECASE):
                    raise RuntimeError("Denver asked for a phone call instead of the online form for this type of report")
                raise
            description_box.fill(description)
            page.get_by_role("button", name="Next").click()

            step = "enter the location"
            address_box = page.get_by_role("textbox", name=re.compile(r"Enter an address", re.IGNORECASE))
            address_box.click()
            address_box.fill(address)
            # Denver's suggestions appear in a list under the box; with no match it shows one "No results found" row.
            # Denver has changed this list's markup before (Nov 6: suggestions showed on screen but the selectors found none),
            # so besides the known selectors, any visible text that holds the house number and the street counts as a suggestion.
            by_text = (rf"\b{re.escape(street_number)}\b.*{re.escape(street_words[0])}" if street_number and street_words
                       else (re.escape(street_words[0]) if street_words else r"\bDenver\b"))
            results = page.locator("#search-results ion-item, [role='option'], .pac-item").or_(
                page.get_by_text(re.compile(by_text, re.IGNORECASE)))
            def shown_results():
                """The suggestions a person can see now (a hidden duplicate, say a screen-reader copy, is not one)."""
                out = []
                for loc in results.all():
                    try:
                        if loc.is_visible():
                            out.append(loc)
                    except Exception:
                        pass
                return out

            def wait_for_results(timeout_ms):
                deadline = time.monotonic() + timeout_ms / 1000
                while time.monotonic() < deadline:
                    if shown_results():
                        return True
                    page.wait_for_timeout(300)
                return False

            if not wait_for_results(10_000):
                # Nothing appeared (the search sometimes needs real key presses, or dislikes the city/ZIP part). Try once more:
                # clear the box and type only the number and street, key by key, like a person. The pick below still checks
                # the street and the number, and the chosen address is checked again after the click.
                short = re.sub(r",.*$", "", address).strip()
                log.warning("311 address search offered nothing for '%s'; retrying with '%s' typed in.", address[:60], short[:60])
                address_box.fill("")
                address_box.press_sequentially(short, delay=60)
                if not wait_for_results(10_000):
                    clues = _suggestion_clues(page, street_number, street_words[0] if street_words else "")
                    raise RuntimeError(f"no address suggestions for '{address[:40]}' (also tried '{short[:30]}'). Page: {clues}")
            page.wait_for_timeout(1_500)  # let the list settle on the final text
            visible = shown_results()
            offered = []
            for loc in visible:
                try:
                    offered.append(loc.inner_text(timeout=2_000).strip())
                except Exception:
                    offered.append("")
            pick = next((i for i, text in enumerate(offered)
                         if all(w in _norm(text) for w in street_words)
                         and (not street_number or street_number in _norm(text))), None)
            if pick is None:
                raise RuntimeError(
                    f"Denver's address search has no match for '{address[:60]}' (it offered: "
                    f"{'; '.join(offered)[:120] or 'nothing'}). Check that stations.report_location is a real street address."
                )
            visible[pick].click()

            # Never file at the wrong place: if the field is empty or shows another street or block, stop.
            page.wait_for_timeout(500)
            chosen = (address_box.input_value() or "").strip()
            chosen_words = _norm(chosen)
            same_street = bool(street_words) and all(w in chosen_words for w in street_words)
            same_block = not street_number or street_number in chosen_words
            if not (same_street and same_block):
                raise RuntimeError(f"address field shows '{chosen[:60]}' instead of '{address[:60]}'")
            page.get_by_role("button", name="Next").click()

            step = "enter contact details"
            page.get_by_role("textbox", name="first-name-input").fill(REPORTER["first"])
            page.get_by_role("textbox", name="last-name-input").fill(REPORTER["last"])
            page.get_by_role("textbox", name="email-input").fill(REPORTER["email"])
            if REPORTER["phone"]:
                page.get_by_role("textbox", name="phone-input").fill(REPORTER["phone"])
            page.get_by_role("button", name="Next").click()

            submit = page.get_by_role("button", name="Submit Case")
            submit.wait_for(state="visible")
            if mode == "review":
                shot = _screenshot(page, f"review_{tag}")
                return False, f"Review mode: form filled in but NOT submitted. Screenshot: {shot}", FAILED

            step = "record that the submission is starting"
            if before_submit is not None:
                try:
                    recorded = before_submit()
                except Exception as exc:
                    recorded = False
                    log.error("before_submit failed: %s", _short(exc))
                if recorded is False:
                    return False, "Could not record that the submission was starting, so it was NOT submitted (safe to try again).", FAILED

            # ---- Point of no return: the case may exist from here on, so never retry. ----
            step = "submit the case"
            clicked = True
            submit.click()

            step = "confirm the submission"
            try:
                submit.wait_for(state="hidden", timeout=20_000)  # the button is gone (it may only be "sending")
                advanced = True
            except PlaywrightTimeout:
                advanced = False
            # The Submit button hides at once, but the page can sit on "Please Review your ticket info" for several seconds before
            # the confirmation page replaces it (the Nov 6 screenshot caught it there). The confirmation is only here when that
            # review text is gone.
            moved_on = False
            if advanced:
                try:
                    page.get_by_text(re.compile(r"Please Review your ticket info", re.IGNORECASE)).first.wait_for(
                        state="hidden", timeout=CONFIRM_WAIT_MS)
                    moved_on = True
                except PlaywrightTimeout:
                    pass
            try:
                page.wait_for_load_state("networkidle", timeout=10_000)
            except PlaywrightTimeout:
                pass
            case_number = find_case_number(page.inner_text("body"))
            shot = _screenshot(page, tag)
            if case_number:
                return True, f"Submitted. Case {case_number}. Screenshot: {shot}", COMPLETED
            if moved_on:
                # Denver's confirmation page ("Issue Submitted.") gives no case number; it is emailed to the contact address
                # ("Denver Case 11841366 Update.", checked Nov 6 2026), so the number is added to the report afterwards.
                return True, f"Submitted. Denver emails the case number to the contact address. Screenshot: {shot}", COMPLETED
            if advanced:
                return False, (
                    "Clicked Submit Case and the button went away, but the page never left the review step. The case may or may "
                    f"not exist: check before filing again. Screenshot: {shot}"
                ), UNCONFIRMED
            return False, (
                "Clicked Submit Case but saw no confirmation. The case may or may not exist: "
                f"check before filing again. Screenshot: {shot}"
            ), UNCONFIRMED
        except Exception as exc:
            shot = _screenshot(page, f"error_{tag}")
            log.error("311 form failed at '%s': %s", step, _short(exc))
            if clicked:
                return False, (f"Error after clicking Submit Case ('{step}': {_short(exc)}). The case may or may not exist: "
                               f"check before filing again. Screenshot: {shot}"), UNCONFIRMED
            return False, f"Failed at '{step}': {_short(exc)}. Nothing was submitted. Screenshot: {shot}", FAILED
        finally:
            context.close()
            browser.close()


# ----------------------------------------------------------------- public API ---

def submit_daily_summary_report(
    total_count, summary_date=None, peak_db=None, location_address=None, peak_window=None,
    lf_count=0, station_name=None, limit_dba=None, lf_delta=None, distance_ft=None, report_location=None,
    before_submit=None, corridor=None, segment=None, lf_floor=None,
):
    """Files one summary report for a day. Returns (ok, message, outcome); see _file_report.

    total_count is the number of events at or above the dBA threshold and lf_count the number
    of events under it that were flagged only by the dBC - dBA rule. Peak level and busiest
    hour are left out of the text unless supplied, so nothing is ever made up.
    The report goes in at report_location (the station's public point, 2-3 blocks from the monitor) and describes the
    stretch "corridor between segment"; location_address (the host's address) is never used for filing.
    """
    if not total_count and not lf_count:
        return False, "Nothing to report.", FAILED
    if not report_location or not str(report_location).strip():
        return False, ("No public report location set for this station (stations.report_location). Not filing, so the "
                       "host's address is never used."), FAILED
    form_address, point_desc = block_location("", report_location)
    area = stretch_phrase(corridor, segment) or point_desc
    summary_date = summary_date or datetime.now(STATION_TZ).strftime("%Y-%m-%d")
    description = build_summary_description(
        summary_date=summary_date, address=form_address, station_name=station_name,
        total_count=total_count, lf_count=lf_count, peak_db=peak_db, peak_window=peak_window,
        limit_dba=limit_dba if limit_dba is not None else DEFAULT_LIMIT_DBA,
        lf_delta=lf_delta if lf_delta is not None else DEFAULT_LF_DELTA,
        distance_ft=distance_ft if distance_ft is not None else SENSOR_DISTANCE_FT,
        location_desc=area, lf_floor=lf_floor,
    )
    return _file_report(description, form_address, f"summary_{summary_date}", before_submit=before_submit)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Fill in (and optionally submit) a sample Denver 311 report.")
    parser.add_argument("--address", required=True,
                        help="the station's report_location, used exactly as typed (as a real report would)")
    parser.add_argument("--corridor", default="", help="e.g. 'Federal Blvd' (optional, for the report text)")
    parser.add_argument("--segment", default="", help="e.g. 'W 32nd Ave to W 38th Ave' (optional)")
    parser.add_argument("--mode", choices=["review", "submit"], default="review",
                        help="review (default) stops before Submit Case")
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    args = parser.parse_args()
    # Same path as submit_daily_summary_report: the address goes in exactly as given, never rounded to a block.
    form_address, point_desc = block_location("", args.address)
    text = build_summary_description(
        summary_date=datetime.now(STATION_TZ).strftime("%Y-%m-%d"), address=form_address,
        total_count=3, lf_count=2, peak_db=91.4, peak_window="10:00 PM - 11:00 PM",
        location_desc=stretch_phrase(args.corridor, args.segment) or point_desc,
    )
    print(f"Location sent to 311: {form_address}\n")
    print(text, f"\n({len(text)} characters)\n")
    print(_file_report(text, form_address, "cli_test", mode=args.mode, headed=args.headed))
