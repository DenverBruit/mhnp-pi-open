# mhnp-pi-open: the code that runs on every meter

The code that runs on every Mile High Noise Project meter: the sound monitor and the 311 report filer. Published so that
researchers, city staff and anyone else can check how the numbers are made. See `LICENSE`, and the notes at the end of this file.

It never holds anything secret: each Pi's `.env` (with its device token), database and reports stay on that Pi (see `.gitignore`).

| File | What it is |
|---|---|
| `main.py`, `pulse.py`, `siren_detector.py`, `denver_311.py` | the monitor (and, with `ROLE=filer`, the 311 filer) |
| `setup.sh` | sets a Pi up from scratch (packages, model, service, device token, staying online). Safe to re-run. `bash setup.sh network` redoes just the staying-online part: Wi-Fi power saving off, Wi-Fi retries forever, a network check that reconnects a dropped Wi-Fi (reboots after ~30 min offline), and a hardware watchdog. `bash setup.sh service` redoes just the monitor's service, including its watchdog (restarts a stuck monitor; reasons in `restarts.log`) |
| `pi-git-setup.sh` | **once per Pi**: makes `~/Documents` a copy of this repo (no key or login needed) |
| `requirements*.txt` | the Python packages and their exact versions (what meter-01 ran on Nov 14 2026), split by job: `requirements.txt` for every Pi, `-meter` (microphone, sound model) and `-meter-optional` (scipy, the model runtime) for meters, `-311` (Playwright) for the filer and any meter that files reports; `setup.sh` installs the ones that fit, so every Pi of a kind matches and carries nothing it doesn't use |
| `update.sh` | brings a Pi up to date, restarts the monitor, **rolls back automatically** if it doesn't come up |
| `check_meter.sh` | checks a meter end to end and says what's wrong |

---

## Day to day: changing the code

1. Change the code in this repo and merge it to `main`.
2. On each meter, in its Raspberry Pi Connect shell:
   ```bash
   bash ~/Documents/update.sh
   ```
   It shows what's changing, syntax-checks it, restarts the monitor and watches it for 40 seconds. If the monitor doesn't
   start properly, it puts the previous version back by itself and tells you. Every update and rollback is noted in
   `~/Documents/update.log`.
   - `bash ~/Documents/update.sh --check` only shows what would change.
   - If someone edited code directly on that Pi, it stops and says so. `--force` saves those edits to `Archive/` as a
     `.patch` file and replaces them.
3. Optional: `bash ~/Documents/check_meter.sh` to confirm all is well.

Tip: update one meter first, check it, then do the rest.

---

## One-time: set up a Pi (new, or one that followed the old private repo)

This repo is public, so a Pi needs no key or login to fetch it.

1. **Get `pi-git-setup.sh` onto the Pi.** Open the file on github.com, click **Raw**, and copy everything. In the
   Pi's Connect shell, type `mkdir -p ~/Documents && cat > ~/Documents/pi-git-setup.sh` (a fresh Lite OS has no
   Documents folder yet), press Enter, paste, then press **Ctrl+D**.
2. Run it:
   ```bash
   bash ~/Documents/pi-git-setup.sh
   ```
   It makes `~/Documents` follow this repo. `.env`, `venv`, the database and the model are left alone. Any code file
   that differed from the repo is copied to `Archive/pre-git-<date>/` first. If the Pi still followed the old private
   repo, it is pointed at this one; the script then tells you the old key on GitHub can be deleted.
3. Restart onto the repo's code and check it:
   ```bash
   sudo systemctl restart noise_monitor.service
   bash ~/Documents/check_meter.sh
   ```

A Pi that already follows a repo can also be moved by hand:
`cd ~/Documents && git remote set-url origin https://github.com/DenverBruit/mhnp-pi-open.git && bash update.sh`.

---

## Naming

Every Pi is named after the **physical unit**, not the station it serves, because units move between stations.

| What | Convention | Example |
|---|---|---|
| Hostname | `mhnp-NN`, numbered in build order, never reused | `mhnp-03` |
| The 311 filer Pi | `mhnp-311` | |
| Username | `mhnp` on every Pi. Not `pi`. | `/home/mhnp/Documents` |
| Box label, Raspberry Pi Connect name | same as the hostname | `MHNP-03` |
| Station ID (Supabase, the site) | `meter-NN`: *where* a monitor is | `meter-01` |

The device token links a Pi's serial to a station, so a swap is just "mhnp-03 now runs meter-01". Existing Pis keep their
old names until they're next rebuilt. SSH stays off: Raspberry Pi Connect is the remote shell.

---

## Building a new meter

About 30–45 minutes, most of it waiting. Do it at home, then take the finished meter to the host.

**Why not copy a finished SD card?** Each meter has its own identity: its Raspberry Pi Connect sign-in, its GitHub key,
its device token and its `.env`. A copied card would share all of those with the original. The steps below are the
"image", and `setup.sh` does almost all the work.

1. **Flash the card.** In Raspberry Pi Imager, choose your Pi model and **Raspberry Pi OS (64-bit)**. In the
   customisation settings:
   - **Hostname:** the next unit number, e.g. `mhnp-03` (see Naming)
   - **Username and password:** `mhnp`, with a strong password of its own
   - **SSH:** leave it off
   - **Wi-Fi:** your home Wi-Fi, for now
   - **Time zone:** America/Denver
   - **Raspberry Pi Connect:** turn it on, if your version of Imager offers it
2. **Assemble and boot** with the sound sensor (on I2C) and the fan connected. If the sensor is powered through a GPIO
   with the Adafruit TCA4307 buffer (so the meter can power-cycle it), add to `.env` after setup:
   `SENSOR_POWER_GPIO=27` and `SENSOR_BUS_EN_GPIO=22` (sensor power from GPIO 27, physical pin 13; buffer EN from GPIO 22,
   pin 15), then `sudo systemctl restart noise_monitor.service`.
   After any power-up the monitor waits 1.5 s before taking readings (`SENSOR_SETTLE_SECONDS`; the maker says the sensor talks
   after ~100 ms but its readings need about a second). After a power cycle the log says "Power cycle confirmed" if the sensor
   really reset, or warns that it "did not fully lose power" (check the buffer wiring). The legacy sensor draws about 2 mA, so a GPIO
   pin can power it; its 15 uF input capacitor is the one thing to test (cycle it 50 times, then `vcgencmd get_throttled` should be 0x0).
   **Oct third-octave bands (automatic on an Oct sensor):** the monitor reads the sensor's VERSION at every start, so nothing needs
   setting in `.env`: on an Oct sensor it sets the sensor's averaging time to 125 ms and stores, with each loud pass, the 27 band
   levels (20 Hz to 8 kHz, unweighted) at the reading where the pass peaked in dBA and at the one where it peaked in dBC; on a
   legacy sensor it does nothing; a swapped sensor just works. `OCT_BANDS=0` switches it off. Run `oct_bands.sql` in Supabase first
   (from the mhnp-db-open repo), or the bands are dropped on upload, and do the by-hand register check in that repo's notes. The log
   says "Oct band recording on" at each start. The meter also reports the sensor model and what it records to the database
   (`devices.sensor_model`, `devices.bands_mode`; run `devices_sensor_model.sql`).
   **Oct band series (optional, needs the Oct bands above):** add `OCT_SERIES=1` as well to keep every band reading of each pass
   that counts as an event (about four a second while the sound is loud enough to read bands, up to the pass's maximum length),
   not just the two peak ones, so the spectrum can be followed through the pass. About 3 KB per event; passes that are not events
   keep their two peak band sets only, because most passes are not events and a series on each would be most of the storage.
   `OCT_SERIES=all` keeps the series of every pass instead. Run `oct_band_series.sql` in Supabase first
   (mhnp-db-open), or the series is dropped on upload. Meant for a research meter, not the whole network.
   **Pulse numbers (optional, needs the Oct bands above):** add `OCT_PULSE=1` to measure the thumping of loud vehicles. While a
   pass is loud the meter reads the 40-200 Hz bands (63-160 Hz until Dec 20 2026) about 40 times a second and stores five numbers with the pass: `pulse_hz` (the
   strongest rate of beating, 2 to 16 a second), `pulse_db` (its swing), `pulse_share` (how regular it is, 0 to 1), `pulse_s` and
   `pulse_spec` (the whole beating spectrum, 57 numbers), plus `pulse_peak`: the raw readings (times and levels) of the pass's loudest 4 seconds, about 1 KB, so a vehicle inside a blended pass can be measured on its own (`band_hz` in it names the bands; windows without it are 63-160 Hz). The rest of the raw readings are not stored. It sets the sensor's averaging time to
   31 ms (`OCT_PULSE_TAVG_MS`, 16 to 125) instead of 125 ms, which also changes the band levels and may change dBA/dBC, so use it on a
   research meter only. Run `pass_pulse.sql` and `pass_pulse_peak.sql` in Supabase first (mhnp-db-open), or the numbers are dropped on upload. `pulse.py`
   has the definitions. The log's "Oct band recording on" line says the averaging time in use.
   **Night pass floor (optional):** `PASS_FLOOR_NIGHT_DBA=62` (and optionally `PASS_FLOOR_NIGHT_DBC`) lowers the pass floor from 22:00 to
   06:00 local time (`PASS_NIGHT_START_HOUR`, `PASS_NIGHT_END_HOUR`) so the ordinary traffic is recorded overnight, when most passes
   are a single vehicle, while the day keeps the usual floors. No restart is needed at 22:00 or 06:00. Passes only: events do not change.
3. **Raspberry Pi Connect.** If Imager didn't set it up, on the Pi run `rpi-connect on` and `rpi-connect signin` (Raspberry
   Pi OS Lite already includes the Lite version of Connect; don't install the full `rpi-connect` on it). Then run
   `sudo loginctl enable-linger mhnp` (`setup.sh` does this too). Without it Connect only starts after someone logs in at
   the keyboard, so a Pi that reboots or loses power drops off Connect until then. From here on, do everything from the
   Connect shell.
4. **Code access.** Follow "move an existing meter over", steps 1–4. It creates `~/Documents` with the code.
5. **Make its device token.** Find the Pi's serial with `awk '/^Serial/ {print $3}' /proc/cpuinfo`. Then in the Supabase
   SQL editor run (while testing at home use the hidden `bench-zero` station; see mhnp-db-open `sql/bench_station.sql`):
   ```sql
   select public.issue_device_token('<serial>', 'bench-zero');
   ```
   Copy the token it returns (it starts with `mhnd_`). It is shown only once.
6. **Set it up:**
   ```bash
   cd ~/Documents && bash setup.sh
   ```
   Paste the token when asked. This installs everything, downloads the audio model, and starts the monitor.
   A new meter gets `FILE_311="0"` in `.env`: it only measures, and the 311 filer Pi files its reports (see below).
   On a Pi Zero 2 (no fan; GPIO 17 powers the sensor) plain `bash setup.sh` is enough (`SKIP_FAN=1` still works). Setup sees it is a Pi Zero and
   adds `SENSOR_POWER_GPIO="17"` to `.env`, so the monitor can switch a stuck sensor off and on by itself (another pin:
   `SENSOR_POWER_GPIO=27 bash setup.sh`; none: `SENSOR_POWER_GPIO= bash setup.sh`). `check_meter.sh` says whether the switch is set. With GPIO 17 powering the sensor, the fan step is skipped by itself. With an INMP441 microphone,
   see "Pi Zero 2 with the INMP441 microphone" below.
7. **Check it:**
   ```bash
   bash ~/Documents/check_meter.sh
   ```
   Every line should say OK. Ideally let it run a day at home, and check it against the reference meter.
8. **Add the host's Wi-Fi before you leave.** This works even though their network is out of range:
   ```bash
   sudo nmcli connection add type wifi con-name host-wifi ssid "THEIR NETWORK" \
        wifi-sec.key-mgmt wpa-psk wifi-sec.psk "THEIR PASSWORD" connection.autoconnect-retries 0
   ```
   At their house it joins on its own. A guest network is best. (`autoconnect-retries 0` means it never stops trying
   to reconnect. `bash setup.sh network` sets that on every saved network too.)
9. **At the host's:** mount it, plug it in, and wait for it to show in Raspberry Pi Connect. Then run `check_meter.sh`.
   **Check the Wi-Fi signal where it is mounted.** `check_meter.sh` shows the signal in dBm: -67 or stronger is solid,
   -67 to -75 is fair (works, but may drop in bad weather), weaker than -75 is a FAIL: move the meter, or put an
   access point or extender near it. A metal box and a wall between it and the router both cost signal, so judge it
   in its final spot with the lid closed. Every meter also reports its signal (and the weakest since the last report)
   to the database every few minutes (`devices.wifi_signal_dbm`, `wifi_signal_min_dbm`, from `wifi_signal.sql` in
   `mhnp-db-open`), and logs a warning when it drops below `WIFI_WARN_DBM` (default -75), so a marginal site shows up
   before it starts dropping out.
   In Supabase, set the station's `sensor_distance_ft` (distance to the middle of the nearest lane) and its corridor.

### Pi Zero 2 with the INMP441 microphone

The INMP441 is a digital (I2S) microphone that feeds the sound-recognition model. It doesn't measure dB: that needs the
I2C sensor, so until the PCB sensor is connected the monitor just keeps looking for it, and nothing is uploaded.

1. **Wire it with the Pi powered off** (wires under about 15 cm):

   | INMP441 | Pi pin | GPIO |
   |---|---|---|
   | VDD | 1 (3.3 V, never 5 V) | – |
   | GND | 6 | – |
   | SCK | 12 | GPIO 18 |
   | WS | 35 | GPIO 19 |
   | SD | 38 | GPIO 20 |
   | L/R | 14 (GND) | – |

2. **Set the Pi up with the mic option** (after the code and token steps above):
   ```bash
   cd ~/Documents && MIC=inmp441 SKIP_FAN=1 bash setup.sh
   sudo reboot
   ```
   `MIC=inmp441` edits `config.txt` and writes `/etc/asound.conf` for you, and is remembered in `.env`.
3. **Check the mic hears:** `arecord -l` should list `sndrpigooglevoi`. Then
   `arecord -D mic -f S32_LE -r 48000 -c 1 -V mono -d 15 /dev/null` shows a level bar that should jump when you clap.
4. **Check the sound model:** `sudo systemctl stop noise_monitor.service`, then
   `cd ~/Documents && ./venv/bin/python3 -u test_mic.py 2>/dev/null`. Sirens should show `siren=True`; speech, music and
   traffic should not; `clip` should stay near 0. `Ctrl+C` to stop, then `sudo systemctl start noise_monitor.service`.

---

## Spotting beside the meter: the local feed

A person spotting vehicles by eye needs to see events as they happen. Through the database an event only shows up 15+ seconds
late (it is sent after it ends, uploaded, then the spotter page polls for it). With the local feed the meter serves the same
numbers over the home network:

1. On the meter, add `LOCAL_FEED_PORT=8080` to `.env` and restart (`bash update.sh` pulls this code and restarts the service).
2. On a phone on the same Wi-Fi, open `http://<the meter's address>:8080/`. That is the Spotter page. The live card says
   "Direct from the meter", shows the event in progress, and each event's card appears about 3 seconds after the sound ends.
3. If the feed drops, the page falls back to the database by itself and says so.

It is off unless `LOCAL_FEED_PORT` is set. It is read-only, stores and uploads nothing, answers only private-network addresses
(a port forwarded to the internet by mistake still shows nothing), and has no login because it shows the same numbers the public
site shows. `spotter.html` here is a copy of the website's page; a test in the private site-tests repo fails if they differ.

## The 311 filer Pi (`mhnp-311`)

Filing a 311 report means running a full Chromium browser, which a Pi Zero 2 meter can't do safely next to the sound model.
So one Pi at home (a Pi 4) files the queued reports for **every** station; the meters only measure. It has no sensor or
microphone, and it takes each station's numbers for the day from the database (mhnp-db-open `sql/report_filer.sql`).

1. Build it like a meter (steps 1-4 above, hostname `mhnp-311`), without the sensor or microphone.
2. Token, in the Supabase SQL editor: `select public.issue_filer_token('<serial>');`
3. `cd ~/Documents && ROLE=filer bash setup.sh` and paste the token. (`ROLE=filer` is kept in `.env`.)
4. `bash ~/Documents/check_meter.sh` should say the filer is watching every station's queue.
5. Then switch filing off on any meter that still does it: add `FILE_311="0"` to its `.env` and
   `sudo systemctl restart noise_monitor.service`. Until then both can run side by side safely: whichever picks a report
   up first files it, and neither ever touches a report the other picked up.

---

## The "no audio" promise

Hosts are told no audio is ever saved. The code can't save audio at all (clip saving was removed). The one related feature is
`AUDIO_CAPTURE=1` in a Pi's `.env`: it saves and uploads *numbers that describe* each event's sound, never the sound. `setup.sh`
never turns it on, and `check_meter.sh` warns if it is on, or if an old `SAVE_CLIPS` line or `clips` folder is still on the Pi.
Use it only on the project's own test meter, and run `check_meter.sh` before a meter goes to a host.

`AUDIO_PASS_CAPTURE=1` (research, added Dec 21 2026) does the same kind of thing for *every pass*, not only events, and keeps it on the
Pi: one line per pass in `pass_sound.jsonl` (never uploaded), made of the pass's own levels and numbers from the audio that ended at
its loudest-dBC reading: a 2 Hz spectrum from 20 to 250 Hz, the strongest low line every 0.5 s, low/mid/high level tracks, and the
27 third-octave levels. No audio, and none of the sound-model numbers that `AUDIO_CAPTURE` keeps. It needs the same sound model as the siren
check, runs on its own thread (a slow Pi drops passes, never delays the meter), stops at `AUDIO_PASS_CAPTURE_MAX` (default 3000)
passes, and `check_meter.sh` warns while it is on or while the file is still there. Test meter only; delete the file when done.

---

## If a meter is lost, stolen or retired

Cut it off in two places. Neither affects the other meters.
1. **Supabase:** `select public.revoke_device_token('<serial>');` (it can no longer write anything).
2. **Raspberry Pi Connect:** remove the device from your account.

The code in this repo is public and secret-free, so there is nothing to cut off on GitHub.

---

## About this repo

- **Published as-is.** This is a one-person project in testing. There is no support, no help porting it to other cities,
  and pull requests may not be reviewed. Bug reports about how events are counted are welcome (Issues). Security
  problems: see `SECURITY.md`.
- **How events are counted.** An extremely loud vehicle is a sustained event at 85+ dBA, or 85+ dBC with dBC more than 15 dB
  above dBA, measured about 50 ft from the lane. Readings in high wind or rain are set aside. No audio is recorded or
  stored. The full rules are on milehighnoiseproject.org (How the Monitors Work).
- **Not legal evidence.** The readings document a pattern. They are not evidence about any single vehicle.
- **License.** The code is Apache-2.0 (`LICENSE`, `NOTICE`). The names "Mile High Noise Project" and "MHNP" and the project's
  logos are not covered by that license: forks should use their own name.
- **Privacy.** Hosts are never named and monitors are shown only by corridor. Please don't try to work out where meters are.
- The tests live in the companion repo `mhnp-db-open` (`tests/run_all.py`), which also holds the database definition.
