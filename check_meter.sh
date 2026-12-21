#!/usr/bin/env bash
# Check a meter end to end: the monitor, the sensor, the clock, its login, the site, remote access and the Pi's health.
# Run it after building a new meter, after an update, or whenever something seems off:
#
#   bash ~/Documents/check_meter.sh
#
# Prints a line per check and exits non-zero if anything failed.
set -uo pipefail

DIR="${DIR:-$HOME/Documents}"
SERVICE="${SERVICE:-noise_monitor.service}"
SITE="${SITE:-https://milehighnoiseproject.org}"
fails=0; warns=0
ok()   { printf '  \033[32mOK\033[0m    %s\n' "$*"; }
bad()  { printf '  \033[31mFAIL\033[0m  %s\n' "$*"; fails=$((fails + 1)); }
warn() { printf '  \033[33mWARN\033[0m  %s\n' "$*"; warns=$((warns + 1)); }

echo "Checking $(hostname) ($(date '+%b %d %H:%M'))"
cd "$DIR" 2>/dev/null || { bad "no folder $DIR"; exit 1; }

# 1. the monitor service
if systemctl is-active --quiet "$SERVICE"; then ok "monitor is running"; else bad "monitor is NOT running  (sudo systemctl status $SERVICE)"; fi
if systemctl is-enabled --quiet "$SERVICE" 2>/dev/null; then ok "monitor starts on boot"; else bad "monitor won't start on boot  (sudo systemctl enable $SERVICE)"; fi

started="$(systemctl show -p ActiveEnterTimestamp --value "$SERVICE" 2>/dev/null)"
log="$(journalctl -u "$SERVICE" --since "${started:-1 hour ago}" --no-pager -o cat 2>/dev/null || true)"

role="$(grep -m1 '^ROLE=' .env 2>/dev/null | cut -d= -f2- | tr -d '"')"
mic="$(grep -m1 '^MIC=' .env 2>/dev/null | cut -d= -f2- | tr -d '"')"
if [ "$role" = "filer" ]; then
# 2. the 311 filer (it has no sensor)
echo "  (this Pi is the 311 filer: it files every station's reports and has no sensor)"
if printf '%s\n' "$log" | grep -q "311 filer: filing"; then ok "the 311 filer is watching every station's queue"
else bad "the 311 filer isn't watching the queue  (journalctl -u $SERVICE -n 50)"; fi
if ls "$HOME"/.cache/ms-playwright/chromium* >/dev/null 2>&1; then ok "the browser for the 311 form is installed"
else bad "the browser for the 311 form isn't installed  (ROLE=filer bash setup.sh)"; fi
last="$(printf '%s\n' "$log" | grep -oE "Report [0-9]+ (completed|failed|UNCONFIRMED).*" | tail -n1 | cut -c1-120)"
[ -n "$last" ] && ok "latest report since the filer started: $last"
if printf '%s\n' "$log" | grep -q "UNCONFIRMED"; then warn "a report is UNCONFIRMED: check Denver 311 for it before queuing another"; fi
else
# 2. the sensor
if printf '%s\n' "$log" | grep -q "Sensor ready"; then ok "sound sensor found"
elif [ "$mic" = "inmp441" ]; then warn "no dB sensor yet (MIC=inmp441: the microphone only labels sounds, so nothing is measured or uploaded until the PCB sensor is connected)"
else bad "sound sensor not found since the monitor started  (check the cable; sudo i2cdetect -y 1 should show 48)"; fi
if printf '%s\n' "$log" | tail -n 200 | grep -q "No valid sensor data"; then warn "the sensor has been dropping readings recently"; fi
power_gpio="$(grep -m1 '^SENSOR_POWER_GPIO=' .env 2>/dev/null | cut -d= -f2- | tr -d '"')"
if [ -n "$power_gpio" ]; then
  ok "sensor power switch on GPIO $power_gpio: a stuck sensor is switched off and on automatically"
  if printf '%s\n' "$log" | grep -q "did not fully lose power"; then warn "a sensor power cycle didn't fully cut its power: the I2C lines are keeping it on (add the TCA4307 buffer, SENSOR_BUS_EN_GPIO)"
  elif printf '%s\n' "$log" | grep -q "Power cycle confirmed"; then ok "a sensor power cycle since the monitor started really reset the sensor"; fi
elif grep -qa "Zero" /proc/device-tree/model 2>/dev/null; then
  warn "no sensor power switch: a stuck sensor needs someone to unplug the Pi  (SENSOR_POWER_GPIO=17 in .env if its 3.3 V is on pin 11)"
fi
cal="$(printf '%s\n' "$log" | grep -o 'Calibration: .*' | tail -n 1)"
cal="${cal#Calibration: }"
if printf '%s' "$cal" | grep -q "ignored"; then warn "calibration NOT applied: the correction was refused (sensor changed or bad values; see journalctl)"
elif [ -n "$cal" ]; then ok "calibration: $cal"
else ok "calibration: none (raw readings)"; fi
fi

# 2b. the "no audio" promise to hosts (meters only; the 311 filer has no microphone)
if [ "$role" != "filer" ]; then
if grep -Eq '^AUDIO_CAPTURE="?1' .env 2>/dev/null; then
  warn "AUDIO_CAPTURE=1: this meter saves and uploads numbers that describe each event's sound (never the audio). Fine on the project's own test meter; turn it off before a host install  (set AUDIO_CAPTURE=0 in .env, then sudo systemctl restart $SERVICE)"
else ok "no sound-description capture (AUDIO_CAPTURE is off)"; fi
if grep -Eq '^AUDIO_PASS_CAPTURE="?1' .env 2>/dev/null; then
  warn "AUDIO_PASS_CAPTURE=1: this meter keeps numbers that describe the sound of every pass (never the audio) in pass_sound.jsonl on this Pi. Research only: turn it off and delete that file before a host install  (set AUDIO_PASS_CAPTURE=\"0\", then: rm -f pass_sound.jsonl)"
elif [ -f pass_sound.jsonl ]; then
  warn "pass_sound.jsonl is still on this Pi (numbers describing each pass's sound, never audio): delete it with: rm -f pass_sound.jsonl"
else ok "no per-pass sound numbers (AUDIO_PASS_CAPTURE is off)"; fi
if grep -Eq '^SAVE_CLIPS="?1' .env 2>/dev/null; then
  warn "SAVE_CLIPS=1 is still in .env: it does nothing now (audio clips were removed), so delete that line"
fi
if [ -d "$DIR/clips" ]; then
  warn "old audio clip files are still on this Pi  (rm -rf $DIR/clips)"
else ok "no saved audio clips on this Pi"; fi
fi

# 3. the clock
if [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = "yes" ]; then ok "clock is set from the internet"
else bad "clock is NOT confirmed  (nothing uploads until it is; check: timedatectl)"; fi

# 4. this Pi's login and station
if grep -q '^DEVICE_TOKEN=..*' .env 2>/dev/null; then ok "device token is stored"; else bad "no device token  (bash setup.sh token)"; fi
if grep -Eq '^SUPABASE_KEY="?mhnd_' .env 2>/dev/null; then bad "SUPABASE_KEY is a device token, not the public key: every request is refused  (bash setup.sh token, press Enter at the token question)"; fi
station="$(printf '%s\n' "$log" | grep -o "Station id is now '[^']*'" | tail -n1 | cut -d"'" -f2)"
if [ "$role" = "filer" ]; then
    if printf '%s\n' "$log" | grep -q "Device login OK"; then ok "logged in to the database"
    else bad "no 'Device login OK' since the monitor started  (issue_filer_token in Supabase, then bash setup.sh token)"; fi
elif [ -n "$station" ]; then ok "assigned to station $station"; else bad "no station assigned yet  (issue_device_token in Supabase, then bash setup.sh token)"; fi

# 5. readings reaching the website
if [ -n "$station" ]; then
    url="$SITE/api/health?station=$station"
    body_file="$(mktemp)"
    meta="$(curl -sS -m 15 -o "$body_file" -w '%{http_code} %{redirect_url}' "$url" 2>/dev/null)" || meta="000"
    http="${meta%% *}"; redirect="${meta#* }"; [ "$redirect" = "$meta" ] && redirect=""
    body="$(cat "$body_file" 2>/dev/null)"; rm -f "$body_file"
    problem="$(printf '%s' "$body" | grep -o '"problem": *"[^"]*"' | head -n1 | sed 's/^"problem": *"//; s/"$//')"
    if [ "$http" = "200" ] && printf '%s' "$body" | grep -q '"ok": *true'; then
        ok "the website is receiving this meter's readings"
    elif printf '%s %s' "$redirect" "$body" | grep -qi 'cloudflareaccess'; then
        warn "can't check the website: it's behind Cloudflare Access  (add an Access app for /api/health with a Bypass policy for Everyone)"
    elif [ "$http" = "503" ]; then
        bad "the website has no recent reading from $station: ${problem:-no details}  ($url)"
    elif [ "$http" = "404" ]; then
        bad "the website doesn't know a station called $station  ($url)"
    elif [ "$http" = "000" ]; then
        warn "couldn't reach $SITE (is the Pi online?)"
    else
        bad "unexpected answer from the website (HTTP $http)  ($url)"
    fi
fi

# 6. remote access
if command -v rpi-connect >/dev/null 2>&1; then
    if rpi-connect status 2>/dev/null | grep -qi "signed in: *yes"; then ok "Raspberry Pi Connect is signed in"
    else bad "Raspberry Pi Connect is NOT signed in  (rpi-connect signin)"; fi
    if [ "$(loginctl show-user "$(id -un)" --property=Linger --value 2>/dev/null)" = "yes" ]; then ok "Connect starts at boot without a login (lingering on)"
    else bad "Connect only starts after someone logs in at the keyboard: after a reboot or power cut this Pi drops off Connect  (sudo loginctl enable-linger $(id -un))"; fi
else
    bad "Raspberry Pi Connect isn't installed  (on the Lite OS: sudo apt install rpi-connect-lite, then rpi-connect signin)"
fi

# 6b. staying online (set up by: bash setup.sh network)
if systemctl is-active --quiet mhnp-netcheck.timer 2>/dev/null; then ok "network check is on (reconnects the Wi-Fi if it drops)"
else bad "network check is NOT on, so a Wi-Fi dropout can last until someone unplugs the Pi  (bash setup.sh network)"; fi
wd="$(systemctl show -p RuntimeWatchdogUSec --value 2>/dev/null)"
if [ -n "$wd" ] && [ "$wd" != "0" ]; then ok "hardware watchdog is on ($wd)"
else warn "hardware watchdog is off: a frozen Pi won't reboot itself  (bash setup.sh network)"; fi
swd="$(systemctl show -p WatchdogUSec --value "$SERVICE" 2>/dev/null)"
if [ -n "$swd" ] && [ "$swd" != "0" ] && [ "$swd" != "infinity" ]; then ok "service watchdog is on ($swd): a stuck monitor restarts itself"
else warn "service watchdog is off: a stuck monitor won't restart itself  (bash setup.sh service)"; fi
wdkills="$(journalctl -u "$SERVICE" --since "-7d" --no-pager -o cat 2>/dev/null | grep -c "Watchdog timeout")"
if [ "${wdkills:-0}" -gt 0 ]; then
    warn "the service watchdog restarted the monitor ${wdkills} time(s) this week; latest reason: $(tail -n1 restarts.log 2>/dev/null | cut -d' ' -f2- || echo unknown)  (restarts.log)"
fi
cycles="$(journalctl -u "$SERVICE" --since "-7d" --no-pager -o cat 2>/dev/null | grep -c "Power-cycled the sensor")"
if [ "${cycles:-0}" -gt 0 ]; then
    warn "the sensor was power-cycled ${cycles} time(s) this week: check its wiring and the box for heat or moisture"
fi
wdev="$(nmcli -t -f DEVICE,TYPE device 2>/dev/null | awk -F: '$2=="wifi" {print $1; exit}')"
if [ -n "$wdev" ] && command -v iw >/dev/null 2>&1; then
    if iw dev "$wdev" get power_save 2>/dev/null | grep -qi ": *on"; then warn "Wi-Fi power saving is on  (bash setup.sh network)"
    else ok "Wi-Fi power saving is off"; fi
fi
if [ -n "$wdev" ]; then
    # Signal strength right now (dBm). Wi-Fi that is on but weak is the usual cause of the dropouts below.
    sig="$(awk -v d="$wdev:" '$1==d {gsub(/\./,"",$4); print $4}' /proc/net/wireless 2>/dev/null)"
    if [ -z "$sig" ]; then warn "Wi-Fi: not connected to a network right now"
    elif [ "$sig" -ge -67 ] 2>/dev/null; then ok "Wi-Fi signal is solid ($sig dBm)"
    elif [ "$sig" -ge -75 ] 2>/dev/null; then warn "Wi-Fi signal is fair ($sig dBm): fine today, but it may drop out in bad weather or when the router is busy; consider a closer router or an extender"
    else bad "Wi-Fi signal is weak ($sig dBm): expect dropouts; move the meter, or add an access point or extender near it"; fi
    weakmin="$(journalctl -u "$SERVICE" --since "-24h" --no-pager -o cat 2>/dev/null | grep -c "Wi-Fi signal is weak")"
    if [ "${weakmin:-0}" -gt 0 ] && [ -n "$sig" ] && [ "$sig" -ge -75 ] 2>/dev/null; then
        warn "the signal dipped below -75 dBm ${weakmin} time(s) in the last day (journalctl -u $SERVICE | grep 'Wi-Fi signal')"
    fi
fi
giveup=()
while IFS=: read -r uuid name; do
    [ -n "$uuid" ] || continue
    [ "$(nmcli -g connection.autoconnect-retries connection show "$uuid" 2>/dev/null)" = "0" ] || giveup+=("$name")
done < <(nmcli -t -f UUID,TYPE,NAME connection show 2>/dev/null | awk -F: '$2=="802-11-wireless" {print $1":"$3}')
if [ "${#giveup[@]}" -gt 0 ]; then
    warn "these Wi-Fi networks stop retrying after 4 tries: ${giveup[*]}  (bash setup.sh network)"
fi
drops="$(journalctl -t mhnp-netcheck --since "-24h" --no-pager -o cat 2>/dev/null | grep -c "reconnecting Wi-Fi")"
reboots="$(journalctl -t mhnp-netcheck --since "-7d" --no-pager -o cat 2>/dev/null | grep -c "rebooting")"
if [ "${drops:-0}" -gt 0 ] || [ "${reboots:-0}" -gt 0 ]; then
    warn "the network dropped recently: ${drops:-0} reconnect(s) in the last day, ${reboots:-0} reboot(s) for it this week  (journalctl -t mhnp-netcheck)"
fi

# 7. code version
if [ -d .git ]; then
    if git fetch -q origin main 2>/dev/null; then
        if [ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ]; then ok "code is up to date ($(git log -1 --format=%h))"
        else warn "newer code is available  (bash update.sh)"; fi
    else warn "couldn't reach GitHub to compare code versions"; fi
    git diff --quiet HEAD || warn "this Pi has local edits to code files  (git diff --stat)"
else
    warn "not set up for updates yet  (bash pi-git-setup.sh)"
fi

# 8. the Pi's health
thr="$(vcgencmd get_throttled 2>/dev/null | cut -d= -f2)"
if [ -z "$thr" ]; then
    warn "couldn't read the power/temperature flags"
elif [ "$((thr))" -eq 0 ]; then
    ok "power and temperature OK (no under-voltage or slowdowns since boot)"
else
    # vcgencmd get_throttled bits: 0-3 = happening now, 16-19 = has happened since boot
    now=(); past=()
    (( thr & 0x1 ))     && now+=("under-voltage")
    (( thr & 0x2 ))     && now+=("CPU speed capped")
    (( thr & 0x4 ))     && now+=("throttled")
    (( thr & 0x8 ))     && now+=("soft temperature limit")
    (( thr & 0x10000 )) && past+=("under-voltage")
    (( thr & 0x20000 )) && past+=("CPU speed capped")
    (( thr & 0x40000 )) && past+=("throttled")
    (( thr & 0x80000 )) && past+=("soft temperature limit")
    join() { local IFS=,; echo "${*}" | sed 's/,/, /g'; }
    if (( thr & 0x1 )); then bad "under-voltage RIGHT NOW ($thr): use the official power supply and a short, thick cable"
    elif (( thr & 0xE )); then bad "slowing down RIGHT NOW: $(join "${now[@]}") ($thr): check the fan and ventilation"
    elif (( thr & 0x10000 )); then warn "under-voltage happened since boot ($thr): check the power supply and cable"
    else warn "since boot: $(join "${past[@]}") ($thr). The Pi got warm enough to slow itself briefly; fine now, but check the fan and ventilation"
    fi
fi
temp="$(vcgencmd measure_temp 2>/dev/null | grep -o '[0-9.]*')"
if [ -n "$temp" ]; then
    if awk "BEGIN{exit !($temp < 70)}"; then ok "CPU temperature ${temp} C"
    elif awk "BEGIN{exit !($temp < 80)}"; then warn "CPU is warm (${temp} C)"
    else bad "CPU is hot (${temp} C): check the fan and ventilation"; fi
fi
free_mb="$(df -Pm "$DIR" | awk 'NR==2 {print $4}')"
if [ "${free_mb:-0}" -gt 1024 ]; then ok "free space $((free_mb / 1024)) GB"; else bad "low disk space (${free_mb} MB free)"; fi

echo
if [ "$fails" -eq 0 ]; then echo "All checks passed${warns:+ ($warns warning(s))}."; else echo "$fails check(s) failed, $warns warning(s)."; fi
[ "$fails" -eq 0 ]
