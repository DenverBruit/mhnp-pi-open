#!/bin/bash
# Noise monitor setup for Raspberry Pi OS (64-bit). Safe to re-run.
#
# Non-interactive use:  SETUP_DEVICE_TOKEN=mhnd_... ./setup.sh   (SETUP_SUPABASE_URL / SETUP_SUPABASE_KEY override the defaults)
# (deliberately NOT SUPABASE_KEY, so an old key exported in ~/.bashrc is never picked up)
#
# Just give this Pi its token (and switch it to the public key), then restart the monitor:  ./setup.sh token
#   The token comes from the SQL editor:  select public.issue_device_token('<this Pi's serial>', '<station id>');   (device_auth.sql)
#   The Pi never needs the Supabase SECRET key: it uses the public key plus its own token.
# Just the "stay online" settings (Wi-Fi power saving off, retries, network check, watchdog):  ./setup.sh network
# Just rewrite the monitor's systemd unit (e.g. to add the service watchdog) and restart it:  ./setup.sh service
# The 311 filer Pi (files the reports for every station; no sensor or microphone):  ROLE=filer ./setup.sh   (kept in .env)
#   Meters set up from scratch get FILE_311="0" in .env: they measure only, and skip the browser the 311 filer needs
#   (and the Playwright package too). The filer skips the microphone packages (numpy, sounddevice, scipy, the sound model).
#   A Pi Zero is detected and gets FILE_311="0" too, even if .env already existed.
# INMP441 I2S microphone (Pi Zero 2 builds):  MIC=inmp441 SKIP_FAN=1 ./setup.sh   (kept in .env as MIC)
#   Sets up config.txt (I2S on, googlevoicehat overlay, onboard audio off) and /etc/asound.conf. Reboot afterwards.
# Sensor power switch: a Pi Zero gets SENSOR_POWER_GPIO="17" in .env (the sensor's 3.3 V wired to GPIO 17, pin 11), so the monitor
#   can switch a stuck sensor off and on. Another pin:  SENSOR_POWER_GPIO=27 ./setup.sh   No switch:  SENSOR_POWER_GPIO= ./setup.sh
#   A value already in .env (even an empty one) is kept on re-runs.
# Fan: switched by the gpio-fan overlay on GPIO 17, on at 60 C. Change with FAN_GPIO=.. FAN_ON_C=.., or skip with SKIP_FAN=1.
#      Needs a fan with a control wire, or a two-wire fan switched through a transistor (see step 2b).
set -euo pipefail

DEFAULT_URL="https://canlnrismlirrnfqpqmv.supabase.co"  # public project URL (it is in index.html too)
PUBLIC_KEY="sb_publishable_kmsN-gDTrMOuhLIBPOMEdA_pi-LqN3p"  # the public (publishable) key, also in index.html

CURRENT_USER=$(whoami)
USER_HOME=$(eval echo "~$CURRENT_USER")
TARGET_DIR="$USER_HOME/Documents"
VENV_DIR="$TARGET_DIR/venv"
ENV_FILE="$TARGET_DIR/.env"
SERVICE_NAME="noise_monitor"

MODEL_FILE="yamnet.tflite"
# Tried in order; every download is validated as a TFLite file before it is kept.
MODEL_URLS=(
    "https://tfhub.dev/google/lite-model/yamnet/tflite/1?lite-format=tflite"
    "https://tfhub.dev/google/lite-model/yamnet/classification/tflite/1?lite-format=tflite"
    # Third-party mirror of the classification model; accepted only if the SHA-256 matches.
    "https://huggingface.co/thelou1s/yamnet/resolve/main/lite-model_yamnet_classification_tflite_1.tflite"
)
MIRROR_MODEL_SHA256="10c95ea3eb9a7bb4cb8bddf6feb023250381008177ac162ce169694d05c317de"
CLASS_MAP_FILE="yamnet_class_map.csv"
CLASS_MAP_URL="https://raw.githubusercontent.com/tensorflow/models/master/research/audioset/yamnet/yamnet_class_map.csv"

NEEDS_REBOOT=0
NEW_ENV=0; [ -f "$ENV_FILE" ] || NEW_ENV=1   # no .env yet: a brand-new Pi

# ---------------------------------------------------------------- helpers ----

# Set or replace KEY="value" in .env (keeps the file private, leaves other lines alone).
set_env() {
    local key="$1" value="$2" tmp
    tmp="$(mktemp)"
    { grep -v "^${key}=" "$ENV_FILE" 2>/dev/null || true; printf '%s="%s"\n' "$key" "$value"; } > "$tmp"
    mv "$tmp" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
}

env_get() {
    grep -m1 "^$1=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- | tr -d '"' || true
}

# INMP441 I2S microphone on the Pi's PCM pins (SCK pin 12, WS pin 35, SD pin 38, L/R to GND). The googlevoicehat overlay
# makes it a capture card called sndrpigooglevoi; asound.conf makes it the default capture device as mono (the plug
# device converts the card's 2 channels). Both files are only touched when they differ, so this is safe to re-run.
setup_inmp441() {
    local cfg=/boot/firmware/config.txt overlay="dtoverlay=googlevoicehat-soundcard" snd=/etc/asound.conf want
    [ -f "$cfg" ] || cfg=/boot/config.txt
    if [ ! -f "$cfg" ]; then
        echo "  Could not find config.txt; add these by hand under [all]:  dtparam=i2s=on  and  $overlay"
    elif grep -qxF "dtparam=i2s=on" "$cfg" && grep -qxF "$overlay" "$cfg" && ! grep -q '^dtparam=audio=on' "$cfg"; then
        echo "  config.txt already set for the INMP441."
    else
        sudo cp "$cfg" "$cfg.bak-$(date +%Y%m%d%H%M%S)"
        sudo sed -i -E '/^#?dtparam=i2s=/d; /^dtoverlay=googlevoicehat-soundcard/d; s/^dtparam=audio=on/dtparam=audio=off/' "$cfg"
        printf '[all]\n# Added by setup.sh (MIC=inmp441)\ndtparam=i2s=on\n%s\n' "$overlay" | sudo tee -a "$cfg" > /dev/null
        NEEDS_REBOOT=1
        echo "  config.txt set: I2S on, $overlay, onboard audio off (takes effect after a reboot; config.txt backed up)."
    fi
    want=$(cat << 'ASOUND_EOF'
pcm.!default {
    type asym
    capture.pcm "mic"
    playback.pcm "null"
}

pcm.mic {
    type plug
    slave {
        pcm "hw:sndrpigooglevoi"
        channels 2
    }
}

ctl.!default {
    type hw
    card sndrpigooglevoi
}
ASOUND_EOF
)
    if [ -f "$snd" ] && [ "$(cat "$snd")" = "$want" ]; then
        echo "  $snd already set."
    else
        printf '%s\n' "$want" | sudo tee "$snd" > /dev/null
        echo "  Wrote $snd (the INMP441 is the default capture device)."
    fi
}

# Run python, pip and playwright through the venv's own interpreter. The launchers in venv/bin (pip,
# playwright, activate) hold the venv's absolute path, so they break if the folder was copied from
# another account or another Pi (for example /home/federalpi/... copied to /home/federalpi2/...).
vpy() { "$VENV_DIR/bin/python3" "$@"; }

venv_is_ours() {
    [ -x "$VENV_DIR/bin/python3" ] && grep -qF "$VENV_DIR" "$VENV_DIR/bin/activate" 2>/dev/null
}

# Does this Pi file 311 reports itself? The filer always does; a meter does unless FILE_311=0 in .env. (Decides whether the
# Playwright package and the Chromium browser are installed.)
needs_browser() { [ "$ROLE" = "filer" ] || [ "$(env_get FILE_311)" != "0" ]; }

# Import every package THIS Pi's job needs and say exactly which ones are missing. The filer has no microphone, so it
# doesn't need numpy, sounddevice, scipy or the sound model; a meter that doesn't file 311 reports doesn't need Playwright.
check_packages() {
    local pair module pkg list="requests:requests smbus2:smbus2 dotenv:python-dotenv"
    MISSING_PKGS=()
    if [ "$ROLE" != "filer" ]; then
        list="$list numpy:numpy sounddevice:sounddevice scipy:scipy ai_edge_litert.interpreter:ai-edge-litert"
    fi
    if needs_browser; then list="$list playwright:playwright"; fi
    for pair in $list; do
        module="${pair%%:*}"; pkg="${pair#*:}"
        if vpy -c "import $module" 2>/dev/null; then
            printf '    ok       %s\n' "$pkg"
        else
            printf '    MISSING  %s\n' "$pkg"
            MISSING_PKGS+=("$pkg")
        fi
    done
}

# A real TFLite flatbuffer: > 1 MB and the file identifier "TFL3" at bytes 4-7.
valid_tflite() {
    local file="$1" size
    size=$(stat -c %s "$file" 2>/dev/null || echo 0)
    [ "$size" -gt 1000000 ] && [ "$(dd if="$file" bs=1 skip=4 count=4 2>/dev/null)" = "TFL3" ]
}

download_model() {
    local tmp url got
    tmp="$(mktemp)"
    for url in "${MODEL_URLS[@]}"; do
        echo "  Trying ${url%%\?*}"
        if curl -fsSL --retry 2 --connect-timeout 15 -o "$tmp" "$url" && valid_tflite "$tmp"; then
            case "$url" in
                *huggingface.co*)
                    got=$(sha256sum "$tmp" | cut -d' ' -f1)
                    if [ "$got" != "$MIRROR_MODEL_SHA256" ]; then
                        echo "  Checksum mismatch, skipping this source."
                        continue
                    fi
                    ;;
            esac
            mv "$tmp" "$MODEL_FILE"
            chmod 644 "$MODEL_FILE"
            return 0
        fi
    done
    rm -f "$tmp"
    return 1
}

# ------------------------------------------------------------- preflight ----

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as your normal user (it uses sudo where needed), not as root." >&2
    exit 1
fi
if ! sudo -v; then
    echo "ERROR: $CURRENT_USER can't use sudo, which this script needs (apt, I2C, the service)." >&2
    echo "From an admin account run:  sudo usermod -aG sudo $CURRENT_USER   then log out and back in." >&2
    exit 1
fi
if [ "$(uname -m)" != "aarch64" ]; then
    echo "WARNING: $(uname -m) detected. Playwright's Chromium and the TFLite wheels need 64-bit Raspberry Pi OS."
fi

mkdir -p "$TARGET_DIR"
cd "$TARGET_DIR"
touch "$ENV_FILE"
chmod 600 "$ENV_FILE"

this_serial() { awk '/^Serial/ {print $3}' /proc/cpuinfo 2>/dev/null || true; }

# Ask for (or take from SETUP_DEVICE_TOKEN) this Pi's token and store it with the public key. $1 = "required" or "optional".
store_token() {
    local token="${SETUP_DEVICE_TOKEN:-}"
    if [ -z "$token" ]; then
        echo "  This Pi's serial: $(this_serial)"
        echo "  Make its token in the Supabase SQL editor:  select public.issue_device_token('$(this_serial)', '<station id, e.g. meter-03>');"
        if [ "$1" = "optional" ] && [ -n "$(env_get DEVICE_TOKEN)" ]; then hint="Enter keeps the saved token"
        elif [ "$1" = "optional" ]; then hint="Enter to skip and add it later with ./setup.sh token"
        else hint="required"; fi
        read -r -s -p "  DEVICE_TOKEN ($hint; input is hidden): " token || true
        echo
    fi
    token="$(printf '%s' "$token" | tr -d '[:space:]')"
    if [ -z "$token" ]; then
        token="$(env_get DEVICE_TOKEN)"
    fi
    if [ -z "$token" ]; then
        [ "$1" = "required" ] && { echo "ERROR: no token given." >&2; exit 1; }
        echo "  No token yet: the monitor records locally and uploads nothing until you run ./setup.sh token"
        return 0
    fi
    case "$token" in
        mhnd_*) ;;
        *) echo "WARNING: that does not look like a device token (they start with mhnd_). Storing it anyway." ;;
    esac
    set_env DEVICE_TOKEN "$token"
    echo "  Token stored in $ENV_FILE."
}

# The monitor's systemd unit. Safe to re-run.
# WatchdogSec: main.py tells systemd "still fine" every few seconds, but only while its sensor loop is going round and every
# worker thread is alive; if that stops for 3 minutes, systemd restarts it (the reason goes in restarts.log). The Pi's
# hardware watchdog (setup_network) separately reboots a Pi that freezes completely.
# StartLimitIntervalSec=0: never give up restarting, however often it has failed (a meter on someone's porch has nobody to
# restart it by hand).
write_service_unit() {
    sudo tee "/etc/systemd/system/${SERVICE_NAME}.service" > /dev/null << SERVICE_EOF
[Unit]
Description=Raspberry Pi Noise Monitoring Service
After=network-online.target time-sync.target
Wants=network-online.target time-sync.target
StartLimitIntervalSec=0

[Service]
User=$CURRENT_USER
WorkingDirectory=$TARGET_DIR
EnvironmentFile=$ENV_FILE
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV_DIR/bin/python3 $TARGET_DIR/main.py
Restart=always
RestartSec=10
TimeoutStopSec=20
WatchdogSec=180
NotifyAccess=main
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
SERVICE_EOF
    sudo systemctl daemon-reload
    echo "  ${SERVICE_NAME}.service written (service watchdog: restarts the monitor if it is stuck for 3 minutes)."
    # The optional sensor power switch (SENSOR_POWER_GPIO in .env) uses Raspberry Pi OS's pinctrl tool.
    if grep -q '^SENSOR_POWER_GPIO="\?[0-9]' "$ENV_FILE" 2>/dev/null && ! command -v pinctrl > /dev/null; then
        sudo apt-get install -y raspi-utils > /dev/null 2>&1 || true
        command -v pinctrl > /dev/null || echo "  WARNING: SENSOR_POWER_GPIO is set but pinctrl isn't installed (sudo apt install raspi-utils)."
    fi
}

# Keep the Pi reachable when the Wi-Fi hiccups or the Pi locks up. Safe to re-run.
# Why (meter-01, Oct 16 2026): the router turned the Pi away twice, NetworkManager decided the password was wrong
# ("no-secrets") and stopped trying for good, so the Pi recorded offline for 9 hours until it was unplugged.
#   1. Wi-Fi power saving off (a known cause of Pi 4 dropouts).
#   2. Every saved Wi-Fi network retries forever instead of giving up after 4 tries.
#   3. mhnp-netcheck, every 2 minutes: if neither the router nor the internet answers, reconnect the Wi-Fi by hand
#      (that gets past NetworkManager giving up), then restart NetworkManager; after ~30 minutes offline, reboot
#      (never within an hour of starting up, so a long internet outage can't cause constant reboots).
#      It only acts when the router itself doesn't answer, so an internet outage at the host does not count.
#      What it did: journalctl -t mhnp-netcheck
#   4. Hardware watchdog: the Pi reboots itself if it freezes completely.
setup_network() {
    if [ "${SKIP_NETWORK:-0}" = "1" ]; then echo "  Skipped (SKIP_NETWORK=1)."; return 0; fi

    if systemctl is-active --quiet NetworkManager; then
        printf '# Added by setup.sh: Wi-Fi power saving off on every network\n[connection]\nwifi.powersave = 2\n' \
            | sudo tee /etc/NetworkManager/conf.d/mhnp-wifi-powersave.conf > /dev/null
        sudo rm -f /etc/NetworkManager/conf.d/wifi-powersave-off.conf   # an earlier hand-made copy of the same setting
        sudo systemctl reload NetworkManager || true
        local wdev uuid name
        wdev="$(nmcli -t -f DEVICE,TYPE device 2>/dev/null | awk -F: '$2=="wifi" {print $1; exit}' || true)"
        [ -n "$wdev" ] && sudo iw dev "$wdev" set power_save off 2>/dev/null || true   # now, not just after the next reconnect
        echo "  Wi-Fi power saving: off."

        while IFS=: read -r uuid name; do
            [ -n "$uuid" ] || continue
            if sudo nmcli connection modify "$uuid" connection.autoconnect-retries 0 2>/dev/null; then
                echo "  Wi-Fi network '$name': retries forever."
            else
                echo "  WARNING: couldn't set retries on Wi-Fi network '$name' (try: sudo nmcli connection modify '$name' connection.autoconnect-retries 0)"
            fi
        done < <(nmcli -t -f UUID,TYPE,NAME connection show 2>/dev/null | awk -F: '$2=="802-11-wireless" {print $1":"$3}')
    else
        echo "  NetworkManager isn't running; skipped the Wi-Fi settings."
    fi

    sudo tee /usr/local/bin/mhnp-netcheck > /dev/null << 'NETCHECK_EOF'
#!/bin/bash
# Installed by setup.sh (bash setup.sh network). Run every 2 minutes by mhnp-netcheck.timer.
# Network down -> reconnect the Wi-Fi (every 6 minutes), restart NetworkManager if that fails, reboot after ~30 minutes.
STATE=/run/mhnp-netcheck.fails
gw=$(ip route show default 2>/dev/null | awk '{print $3; exit}')
if { [ -n "$gw" ] && ping -c2 -W3 "$gw" >/dev/null 2>&1; } || ping -c2 -W3 1.1.1.1 >/dev/null 2>&1; then
    [ -f "$STATE" ] && logger -t mhnp-netcheck "network is back after $(cat "$STATE") failed check(s)"
    rm -f "$STATE"; exit 0
fi
n=$(( $(cat "$STATE" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$STATE"
logger -t mhnp-netcheck "network check failed ($n in a row)"
if [ "$n" -ge 15 ] && [ "$(cut -d. -f1 /proc/uptime)" -gt 3600 ]; then
    logger -t mhnp-netcheck "offline about 30 minutes, rebooting"
    systemctl reboot
elif [ $((n % 3)) -eq 1 ]; then
    wdev=$(nmcli -t -f DEVICE,TYPE device 2>/dev/null | awk -F: '$2=="wifi" {print $1; exit}')
    logger -t mhnp-netcheck "reconnecting Wi-Fi${wdev:+ ($wdev)}"
    nmcli radio wifi on 2>/dev/null
    if [ -z "$wdev" ] || ! nmcli -w 45 device connect "$wdev" >/dev/null 2>&1; then
        logger -t mhnp-netcheck "reconnect failed, restarting NetworkManager"
        systemctl restart NetworkManager
    fi
fi
exit 0
NETCHECK_EOF
    sudo chmod 755 /usr/local/bin/mhnp-netcheck
    sudo tee /etc/systemd/system/mhnp-netcheck.service > /dev/null << 'UNIT_EOF'
[Unit]
Description=Mile High Noise Project network check (reconnects the Wi-Fi if it drops)

[Service]
Type=oneshot
ExecStart=/usr/local/bin/mhnp-netcheck
UNIT_EOF
    sudo tee /etc/systemd/system/mhnp-netcheck.timer > /dev/null << 'UNIT_EOF'
[Unit]
Description=Run the Mile High Noise Project network check every 2 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
UNIT_EOF
    sudo systemctl daemon-reload
    sudo systemctl enable --now mhnp-netcheck.timer > /dev/null
    echo "  Network check: every 2 minutes (what it did: journalctl -t mhnp-netcheck)."

    sudo mkdir -p /etc/systemd/system.conf.d
    printf '# Added by setup.sh: reboot if the Pi freezes completely\n[Manager]\nRuntimeWatchdogSec=15\n' \
        | sudo tee /etc/systemd/system.conf.d/mhnp-watchdog.conf > /dev/null
    sudo rm -f /etc/systemd/system.conf.d/watchdog.conf   # an earlier hand-made copy of the same setting
    sudo systemctl daemon-reexec
    echo "  Hardware watchdog: on (reboots after 15 s of a complete freeze)."
}

if [ "${1:-}" = "network" ]; then
    echo "=== Staying online ==="
    setup_network
    exit 0
fi

if [ "${1:-}" = "service" ]; then
    echo "=== Monitor service ==="
    write_service_unit
    sudo systemctl enable "${SERVICE_NAME}.service" > /dev/null 2>&1 || true
    sudo systemctl restart "${SERVICE_NAME}.service"
    echo "  Restarted. Checking the log in 20 seconds..."
    sleep 20
    if journalctl -u "${SERVICE_NAME}.service" --since "-30s" --no-pager -o cat 2>/dev/null | grep -q "Service watchdog on"; then
        echo "  OK: the service watchdog is on."
    else
        echo "  The log doesn't show 'Service watchdog on' yet: is main.py up to date (bash update.sh)? Check: journalctl -u ${SERVICE_NAME}.service -n 30"
    fi
    exit 0
fi

if [ "${1:-}" = "token" ]; then
    echo "=== Device token ==="
    [ -n "$(env_get SUPABASE_URL)" ] || set_env SUPABASE_URL "${SETUP_SUPABASE_URL:-$DEFAULT_URL}"
    store_token required
    if [ "$(env_get SUPABASE_KEY)" != "${SETUP_SUPABASE_KEY:-$PUBLIC_KEY}" ]; then
        set_env SUPABASE_KEY "${SETUP_SUPABASE_KEY:-$PUBLIC_KEY}"
        echo "  SUPABASE_KEY is now the public key (the secret key is no longer stored on this Pi)."
    fi
    if systemctl list-unit-files "${SERVICE_NAME}.service" > /dev/null 2>&1; then
        sudo systemctl restart "${SERVICE_NAME}.service"
        echo "  Restarted ${SERVICE_NAME}.service. Checking the log in 20 seconds..."
        sleep 20
        recent="$(journalctl -u "${SERVICE_NAME}.service" --since "-30s" --no-pager 2>/dev/null || true)"
        if printf '%s\n' "$recent" | grep -q "Device login OK"; then
            printf '%s\n' "$recent" | grep "Device login OK" | tail -n1
        else
            echo "  No 'Device login OK' yet. Watch with:  journalctl -u ${SERVICE_NAME}.service -f"
        fi
    fi
    exit 0
fi

# This Pi's job: a meter (the default) or the 311 filer (ROLE=filer ./setup.sh). Remembered in .env.
ROLE="${ROLE:-$(env_get ROLE)}"; ROLE="${ROLE:-meter}"
case "$ROLE" in meter|filer) ;; *) echo "ERROR: ROLE must be meter or filer (got '$ROLE')." >&2; exit 1 ;; esac
echo "=== This Pi: $ROLE ==="

echo "=== 0. Supabase credentials ==="
CUR_URL=$(env_get SUPABASE_URL); CUR_URL=${CUR_URL:-$DEFAULT_URL}
CUR_KEY=$(env_get SUPABASE_KEY)
case "$CUR_KEY" in
    sb_secret_*) echo "  The saved key is the SECRET key; this Pi only needs the public key, which replaces it."; CUR_KEY="" ;;
    mhnd_*)      echo "  The saved SUPABASE_KEY is a device token (pasted into the wrong question); the public key replaces it."; CUR_KEY="" ;;
esac
CUR_KEY=${CUR_KEY:-$PUBLIC_KEY}

SUPABASE_URL="${SETUP_SUPABASE_URL:-}"
if [ -z "$SUPABASE_URL" ]; then
    read -r -p "SUPABASE_URL [$CUR_URL]: " SUPABASE_URL || true
    SUPABASE_URL=${SUPABASE_URL:-$CUR_URL}
fi

SUPABASE_KEY="${SETUP_SUPABASE_KEY:-}"
if [ -z "$SUPABASE_KEY" ]; then
    read -r -p "SUPABASE_KEY, the PUBLIC key [Enter = ${CUR_KEY:0:22}...]: " SUPABASE_KEY || true
    SUPABASE_KEY=${SUPABASE_KEY:-$CUR_KEY}
fi
case "$SUPABASE_KEY" in
    sb_secret_*) echo "ERROR: that is the SECRET key. A Pi uses the public (publishable) key plus its own DEVICE_TOKEN." >&2; exit 1 ;;
    # Nov 23 2026: on mhnp-311 the device token was pasted here, so every request got 401. The token comes next, by itself.
    mhnd_*) echo "ERROR: that is this Pi's DEVICE TOKEN, not the public key. Run setup again and press Enter at the SUPABASE_KEY" \
                 "question (the default is the right public key); paste the mhnd_ token at the DEVICE_TOKEN question that follows." >&2; exit 1 ;;
esac

set_env SUPABASE_URL "$SUPABASE_URL"
set_env SUPABASE_KEY "$SUPABASE_KEY"
if [ "$ROLE" = "filer" ]; then
    set_env ROLE filer
    echo "  ROLE=filer: this Pi files the 311 reports for every station."
elif [ -z "$(env_get FILE_311)" ] && { [ "$NEW_ENV" -eq 1 ] || grep -qa "Zero" /proc/device-tree/model 2>/dev/null; }; then
    # A brand-new Pi, or a Pi Zero (512 MB: no room for the 311 browser) whose .env already existed.
    set_env FILE_311 0
    echo "  FILE_311=0: this meter only measures; the 311 filer Pi files its reports."
fi
# The sensor power switch. On a Pi Zero build the sensor's 3.3 V comes from GPIO 17 (pin 11), so the monitor can switch a stuck
# sensor off and back on (main.py: SENSOR_POWER_GPIO). Meter-01 (Pi 4) has its sensor on the 3.3 V pin and needed a trip to unplug
# it on Nov 24 2026 when the sensor read zeros for two hours. A choice already in .env, even an empty one, is kept.
PI_MODEL_FILE="${PI_MODEL_FILE:-/proc/device-tree/model}"
sensor_power_gpio() {
    if [ -n "${SENSOR_POWER_GPIO+x}" ]; then printf '%s' "$SENSOR_POWER_GPIO"; return; fi             # given on the command line
    if grep -q '^SENSOR_POWER_GPIO=' "$ENV_FILE" 2>/dev/null; then env_get SENSOR_POWER_GPIO; return; fi  # chosen before
    [ "$ROLE" = "filer" ] && return 0                                                                # the filer has no sensor
    if grep -qa "Zero" "$PI_MODEL_FILE" 2>/dev/null; then printf '17'; fi
    return 0
}
SENSOR_POWER="$(sensor_power_gpio)"
case "$SENSOR_POWER" in
    "") if [ -n "${SENSOR_POWER_GPIO+x}" ]; then set_env SENSOR_POWER_GPIO ""; echo "  No sensor power switch (SENSOR_POWER_GPIO is empty)."; fi ;;
    *[!0-9]*) echo "ERROR: SENSOR_POWER_GPIO must be a GPIO number, e.g. 17 (got '$SENSOR_POWER')." >&2; exit 1 ;;
    *) set_env SENSOR_POWER_GPIO "$SENSOR_POWER"
       echo "  SENSOR_POWER_GPIO=$SENSOR_POWER: the sensor is powered from GPIO $SENSOR_POWER, so the monitor can restart it if it gets stuck." ;;
esac
store_token optional
if ! grep -q "^# Optional overrides" "$ENV_FILE"; then
    cat >> "$ENV_FILE" << 'ENV_EOF'

# Optional overrides (see main.py). Uncomment to use.
# STATION_TZ="America/Denver"
# DECIBEL_THRESHOLD="85"
# SUBMIT_311="0"                 # test without filing real 311 reports
# MAX_311_REPORTS_PER_DAY="1"
# AUDIO_DEVICE=""                # sounddevice name or index
ENV_EOF
fi

# Older versions of this script exported the key from ~/.bashrc; remove it.
if [ -f "$USER_HOME/.bashrc" ] && grep -qE '^export SUPABASE_(KEY|URL)=' "$USER_HOME/.bashrc"; then
    sed -i -E '/^export SUPABASE_(KEY|URL)=/d' "$USER_HOME/.bashrc"
    echo "Removed old SUPABASE_* exports from ~/.bashrc (open a new shell to clear them)."
fi

echo "=== 1. Updating System & Installing Prerequisites ==="
sudo apt update
sudo apt install -y python3-venv python3-pip git curl portaudio19-dev libportaudio2 i2c-tools alsa-utils

echo "=== 2. Enabling I2C, Permissions & Time Sync ==="
sudo raspi-config nonint do_i2c 0
sudo usermod -aG i2c,audio "$CURRENT_USER"
# Raspberry Pi Connect runs as this account's user service. Without "lingering" it only starts after someone logs in
# at the keyboard, so a headless Pi that reboots or loses power drops off Connect until then (mhnp-03, Nov 8 2026).
if command -v loginctl > /dev/null; then
    if [ "$(loginctl show-user "$CURRENT_USER" --property=Linger --value 2>/dev/null)" = "yes" ]; then
        echo "  Lingering already on: Raspberry Pi Connect starts at boot without a login."
    elif sudo loginctl enable-linger "$CURRENT_USER" 2>/dev/null; then
        echo "  Lingering turned on: Raspberry Pi Connect now starts at boot without a login."
    else
        echo "  WARNING: could not turn on lingering. Without it Connect only starts after a login. Run: sudo loginctl enable-linger $CURRENT_USER"
    fi
fi
sudo modprobe i2c-dev 2>/dev/null || true
# A Pi has no battery clock. main.py's clock guard records events while the clock is unconfirmed, uploads nothing, and corrects
# their times once network time arrives. So the service must NOT wait for time sync at boot (that would record nothing during an
# internet outage): an older version of this script enabled systemd-time-wait-sync, which is switched off again here.
sudo timedatectl set-ntp true 2>/dev/null || echo "  (could not switch on network time; check: timedatectl)"
sudo systemctl disable systemd-time-wait-sync.service 2>/dev/null || true

echo "=== 2a. Microphone ==="
MIC="${MIC:-$(env_get MIC)}"
if [ "$ROLE" = "filer" ]; then
    echo "  The filer has no microphone."
elif [ "$MIC" = "inmp441" ]; then
    set_env MIC inmp441
    setup_inmp441
elif [ -n "$MIC" ]; then
    echo "ERROR: MIC must be inmp441 (got '$MIC'); leave it unset for a USB microphone." >&2; exit 1
else
    echo "  Skipped (USB or existing microphone). For an INMP441 I2S microphone run:  MIC=inmp441 bash setup.sh"
fi

echo "=== 2b. Temperature-controlled fan ==="
# The Pi turns the fan on at FAN_ON_C and off once it has cooled a little below that. GPIO 17 is used because
# I2C (the sound sensor) is on GPIO 2/3, the serial port (an RS485 sensor) on 14/15, and some audio boards use 18.
# Wiring: a fan with a control wire -> control wire to GPIO 17 (physical pin 11). A two-wire fan -> red to 5 V,
# black to an NPN transistor's collector (e.g. PN2222), emitter to GND, base through 1 kOhm to GPIO 17, and a
# 1N4001 diode across the fan (stripe to 5 V). A fan wired straight to 5 V just keeps running all the time.
FAN_GPIO="${FAN_GPIO:-17}"
FAN_ON_C="${FAN_ON_C:-60}"
BOOT_CONFIG=/boot/firmware/config.txt
[ -f "$BOOT_CONFIG" ] || BOOT_CONFIG=/boot/config.txt
if [ "${SKIP_FAN:-0}" = "1" ]; then
    echo "  Skipped (SKIP_FAN=1)."
elif [ "$(env_get SENSOR_POWER_GPIO)" = "$FAN_GPIO" ]; then
    echo "  Skipped: GPIO $FAN_GPIO powers the sound sensor (SENSOR_POWER_GPIO), so it can't also switch a fan. Use FAN_GPIO=.. for a fan."
elif [ ! -f "$BOOT_CONFIG" ]; then
    echo "  Could not find config.txt; add this line by hand:  dtoverlay=gpio-fan,gpiopin=$FAN_GPIO,temp=$((FAN_ON_C * 1000))"
else
    FAN_LINE="dtoverlay=gpio-fan,gpiopin=$FAN_GPIO,temp=$((FAN_ON_C * 1000))"
    if grep -qxF "$FAN_LINE" "$BOOT_CONFIG"; then
        echo "  Fan control already set: GPIO $FAN_GPIO, on at $FAN_ON_C C."
    else
        sudo cp "$BOOT_CONFIG" "$BOOT_CONFIG.bak-$(date +%Y%m%d%H%M%S)"
        sudo sed -i '/^dtoverlay=gpio-fan/d' "$BOOT_CONFIG"     # replace an older fan line, never add a second one
        printf '[all]\n%s\n' "$FAN_LINE" | sudo tee -a "$BOOT_CONFIG" > /dev/null   # [all]: not inside a model-specific section
        NEEDS_REBOOT=1
        echo "  Fan control set: GPIO $FAN_GPIO, on at $FAN_ON_C C (takes effect after a reboot; config.txt backed up)."
    fi
fi

echo "=== 2d. Staying online (Wi-Fi, network check, watchdog) ==="
setup_network

echo "=== 3. Downloading AI Model ==="
if [ -f "$MODEL_FILE" ] && valid_tflite "$MODEL_FILE"; then
    echo "  $MODEL_FILE already present and valid."
else
    [ -f "$MODEL_FILE" ] && echo "  Existing $MODEL_FILE is not a valid TFLite file; replacing it."
    if download_model; then
        echo "  Saved $MODEL_FILE ($(stat -c %s "$MODEL_FILE") bytes)."
    else
        echo "WARNING: could not download a valid YAMNet model. Siren filtering will be disabled."
        echo "         Copy a YAMNet .tflite file to $TARGET_DIR/$MODEL_FILE and restart the service."
    fi
fi

if [ ! -f "$CLASS_MAP_FILE" ]; then
    if curl -fsSL --retry 2 --connect-timeout 15 -o "$CLASS_MAP_FILE" "$CLASS_MAP_URL" \
        && head -n1 "$CLASS_MAP_FILE" | grep -q '^index,mid,display_name'; then
        echo "  Saved $CLASS_MAP_FILE (readable class names in the siren logs)."
    else
        rm -f "$CLASS_MAP_FILE"
        echo "  Could not fetch $CLASS_MAP_FILE (optional; logs will show fewer class names)."
    fi
fi

echo "=== 4. Creating Virtual Environment & Installing Packages ==="
echo "  Account: $CURRENT_USER    Virtual environment: $VENV_DIR    $(python3 --version)"
if [ -d "$VENV_DIR" ] && ! venv_is_ours; then
    echo "  The existing venv was built for a different path or account (a venv can't be copied); rebuilding it."
    python3 -m venv --clear "$VENV_DIR"
elif [ ! -d "$VENV_DIR" ]; then
    python3 -m venv "$VENV_DIR"
fi
vpy -m pip install --upgrade pip
# Each Pi installs only what its job uses (see requirements.txt): every Pi gets the base list; a meter adds the microphone
# and sound-model packages; the 311 filer, and any meter that files its own reports, adds Playwright. One failing package
# makes pip install none of the packages in that command, so the lists that are allowed to fail are installed on their own.
# Exact versions live in the requirements*.txt files next to this script (what the working meters run). Without them
# (setup.sh copied on its own), fall back to the newest version of each.
REQ_FILES=(requirements.txt)
CORE_PKGS=(requests python-dotenv smbus2)
if [ "$ROLE" != "filer" ]; then REQ_FILES+=(requirements-meter.txt); CORE_PKGS+=(numpy sounddevice); fi
if needs_browser; then REQ_FILES+=(requirements-311.txt); CORE_PKGS+=(playwright); fi
CORE_PIP_ARGS=(); HAVE_REQS=1
for f in "${REQ_FILES[@]}"; do
    if [ -f "$TARGET_DIR/$f" ]; then CORE_PIP_ARGS+=(-r "$TARGET_DIR/$f"); else HAVE_REQS=0; fi
done
if [ "$HAVE_REQS" -eq 0 ]; then
    echo "  The requirements files were not all found in $TARGET_DIR: installing the newest version of each package."
    CORE_PIP_ARGS=("${CORE_PKGS[@]}")
fi
if ! vpy -m pip install "${CORE_PIP_ARGS[@]}"; then
    echo "ERROR: installing the core Python packages failed (see the pip message above)." >&2
    exit 1
fi
# A meter's nice-to-have packages (the audio model runtime, a better resampler), pinned to the same versions as meter-01.
# Each is allowed to fail: the monitor still measures without them.
if [ "$ROLE" != "filer" ]; then
    if [ -f "$TARGET_DIR/requirements-meter-optional.txt" ]; then
        OPTIONAL_PKGS=$(grep -vE '^[[:space:]]*(#|$)' "$TARGET_DIR/requirements-meter-optional.txt" || true)
    else
        OPTIONAL_PKGS=$'scipy\nai-edge-litert'
    fi
    while IFS= read -r spec; do
        [ -n "$spec" ] || continue
        if ! vpy -m pip install "$spec"; then
            case "$spec" in
                ai-edge-litert*) echo "WARNING: ai-edge-litert could not be installed on $(vpy -V 2>&1). Siren filtering and audio labels will be off." ;;
                scipy*)          echo "WARNING: scipy could not be installed on $(vpy -V 2>&1). The siren detector will use its numpy fallback (slightly different resampling)." ;;
                *)               echo "WARNING: $spec could not be installed on $(vpy -V 2>&1)." ;;
            esac
        fi
    done <<< "$OPTIONAL_PKGS"
fi
echo "  Checking the packages in $VENV_DIR:"
check_packages
if [ "${#MISSING_PKGS[@]}" -gt 0 ]; then
    echo "WARNING: not importable: ${MISSING_PKGS[*]}"
    echo "  Try:  $VENV_DIR/bin/python3 -m pip install ${MISSING_PKGS[*]}"
fi

echo "=== 5. Installing Playwright Chromium & System Dependencies ==="
if needs_browser; then
    vpy -m playwright install chromium
    sudo "$VENV_DIR/bin/python3" -m playwright install-deps chromium
else
    echo "  Skipped: this meter doesn't file 311 reports (FILE_311=0 in .env), so it doesn't need the browser."
fi

echo "=== 6. This Pi's login ==="
SERIAL=$(this_serial)
if [ -z "$SERIAL" ]; then
    echo "  Could not read the CPU serial from /proc/cpuinfo."
elif [ -n "$(env_get DEVICE_TOKEN)" ]; then
    echo "  Hardware serial $SERIAL; a DEVICE_TOKEN is stored. (A new token: issue_device_token again, then ./setup.sh token)"
else
    echo "  Hardware serial: $SERIAL"
    echo "  In the Supabase SQL editor, register it and make its token in one step:"
    if [ "$ROLE" = "filer" ]; then
        echo "    select public.issue_filer_token('$SERIAL');            (report_filer.sql)"
    else
        echo "    select public.issue_device_token('$SERIAL', '<your-station-id>');     (bench-zero while testing)"
    fi
    echo "  then run:  ./setup.sh token"
    echo "  Until then, readings stay on the Pi and nothing is uploaded."
fi

echo "=== 7. Creating Systemd Service ==="
write_service_unit

echo "=== 8. Hardware Check ==="
if [ "$ROLE" = "filer" ]; then
    echo "  The filer has no sound sensor or microphone to check."
elif [ ! -e /dev/i2c-1 ]; then
    NEEDS_REBOOT=1
    echo "  /dev/i2c-1 is not available yet: reboot once so I2C is enabled."
elif sudo i2cdetect -y 1 2>/dev/null | grep -qE '(^|[[:space:]])48([[:space:]]|$)'; then
    echo "  Sound level sensor found at I2C address 0x48."
elif [ "$MIC" = "inmp441" ]; then
    echo "  No sound level sensor at 0x48 yet. Expected until the PCB sensor is connected; the monitor keeps retrying."
else
    echo "  WARNING: nothing answered at 0x48. Check wiring (SDA/SCL/3V3/GND), then run: sudo i2cdetect -y 1"
fi
if command -v vcgencmd > /dev/null; then
    echo "  CPU $(vcgencmd measure_temp 2>/dev/null)   $(vcgencmd get_throttled 2>/dev/null) (0x0 = never overheated or under-powered)"
fi
if [ "$ROLE" = "filer" ]; then
    :
elif arecord -l 2>/dev/null | grep -q '^card'; then
    echo "  Microphone(s):"
    arecord -l | grep '^card' | sed 's/^/    /'
else
    echo "  WARNING: no audio capture device found; siren filtering will not work until a microphone is connected."
fi

echo "=== 9. Enabling and Starting Service ==="
MISSING=()
for f in main.py pulse.py siren_detector.py denver_311.py; do
    [ -f "$TARGET_DIR/$f" ] || MISSING+=("$f")
done
sudo systemctl daemon-reload
sudo systemctl enable "${SERVICE_NAME}.service"
if [ "${#MISSING[@]}" -gt 0 ]; then
    echo "  Not starting: missing from $TARGET_DIR: ${MISSING[*]}"
    echo "  Copy them there, then run: sudo systemctl restart ${SERVICE_NAME}.service"
elif [ "$NEEDS_REBOOT" -eq 1 ]; then
    echo "  Service is enabled and will start after the reboot."
else
    sudo systemctl restart "${SERVICE_NAME}.service"
fi

echo "=== Setup Complete! ==="
echo "Check status with: sudo systemctl status ${SERVICE_NAME}.service"
echo "View live logs with: journalctl -u ${SERVICE_NAME}.service -f"
echo "To run by hand (stop the service first): sudo systemctl stop ${SERVICE_NAME}.service; source $VENV_DIR/bin/activate; cd $TARGET_DIR; python main.py"
echo "Credentials live in $ENV_FILE (mode 600). To give this Pi a new token: issue_device_token in the SQL editor, then ./setup.sh token"
echo "Pi health (temperature, throttling, fan) is sent with the alive message (device_auth.sql adds its columns)."
[ "$NEEDS_REBOOT" -eq 1 ] && echo "Reboot now:  sudo reboot"
exit 0
