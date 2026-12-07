#!/usr/bin/env bash
# After an update: is the monitor healthy, did anything go wrong in the log, and do today's event counts look like other days?
#
#   bash ~/Documents/check_update.sh            the last 24 hours of the log
#   bash ~/Documents/check_update.sh 6          the last 6 hours
#
# Reads the log and the Pi's own database (read-only). Changes nothing.
set -uo pipefail

DIR="${DIR:-$HOME/Documents}"
SERVICE="${SERVICE:-noise_monitor.service}"
HOURS="${1:-24}"
PY="${PY:-$DIR/venv/bin/python3}"; [ -x "$PY" ] || PY=python3
cd "$DIR" || { echo "No folder $DIR"; exit 1; }

echo "Running:  $(git log -1 --format='%h %ad %s' --date=short 2>/dev/null || echo 'unknown version')"
if systemctl is-active --quiet "$SERVICE"; then
    echo "Monitor:  running since $(systemctl show -p ActiveEnterTimestamp --value "$SERVICE")"
else
    echo "Monitor:  NOT running  (journalctl -u $SERVICE -n 50)"
fi

log="$(journalctl -u "$SERVICE" --since "$HOURS hours ago" --no-pager -o cat 2>/dev/null || true)"
echo
echo "Log, last $HOURS hours (0 is what you want for the first four lines):"
count() { printf '%s\n' "$log" | grep -c "$1" || true; }
printf '  %4s  %s\n' "$(count 'Siren-check queue full')"               "events saved without a siren check because the queue was full"
printf '  %4s  %s\n' "$(count 'event could not be saved')"             "events that could not be saved at all"
printf '  %4s  %s\n' "$(count 'Failed to add the siren check')"        "siren answers that could not be written to a saved event"
printf '  %4s  %s\n' "$(count 'Exceedance worker error')"              "errors in the event worker"
printf '  %4s  %s\n' "$(count 'Noise event closed')"                   "events closed"
printf '  %4s  %s\n' "$(count 'Logged ')"                              "events labelled by the siren check ('Logged ...' lines)"
printf '  %4s  %s\n' "$(count 'No valid sensor data')"                 "failed sensor seconds (the old morning dropout)"

echo
"$PY" - "$DIR/noise_monitor.db" <<'PYEOF'
import sqlite3, sys, datetime
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
now = datetime.datetime.now()
by_now = now.strftime("%H:%M:%S")
local = "date(datetime(timestamp,'localtime'))"
rows = con.execute(f"""
    SELECT {local} AS d,
           SUM(is_siren = 0) AS events,
           SUM(is_siren = 0 AND time(datetime(timestamp,'localtime')) <= ?) AS so_far,
           SUM(is_siren = 0 AND event_class = 'LF') AS rumbles,
           SUM(is_siren = 1) AS sirens
    FROM exceedances
    WHERE {local} >= date('now','localtime','-7 day')
    GROUP BY d ORDER BY d DESC""", (by_now,)).fetchall()
print(f"Events on this Pi by day (local time). 'By {now.strftime('%H:%M')}' is the same part of each day, so today compares fairly.")
print(f"  {'Date':<12}{'Whole day':>10}{'By ' + now.strftime('%H:%M'):>10}{'Rumbles':>9}{'Sirens':>8}")
today = now.strftime("%Y-%m-%d")
for d, ev, so_far, lf, sir in rows:
    mark = "   <- today" if d == today else ""
    print(f"  {d:<12}{ev or 0:>10}{so_far or 0:>10}{lf or 0:>9}{sir or 0:>8}{mark}")
past = [r[2] or 0 for r in rows if r[0] != today]
if past and any(r[0] == today for r in rows):
    t = next(r[2] or 0 for r in rows if r[0] == today)
    avg = sum(past) / len(past)
    print(f"  Today so far: {t}. Average of the other {len(past)} day(s) by this time: {avg:.0f}.")
unsent = con.execute("SELECT COUNT(*), MIN(timestamp) FROM exceedances WHERE synced = 0 AND COALESCE(clock_ok,1) = 1").fetchone()
print()
print(f"Saved on the Pi but not yet uploaded: {unsent[0]}" + (f" (oldest {unsent[1]})" if unsent[0] else "") +
      ". A few recent ones are normal; ones older than a few minutes mean uploads are stuck.")
PYEOF
