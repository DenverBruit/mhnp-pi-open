"""Oct sensor timing test: how fast can the third-octave bands follow a pulsing bass tone?  (Dec 19 2026)

Why: the monitor reads the Oct sensor's 27 band levels 4 times a second with a 125 ms averaging time, so a bass level that
pulses a few times a second is blurred or hidden. This script asks the sensor itself whether a shorter averaging time works and
how much of a known pulse each setting can see. It changes nothing in the database and nothing in the monitor's code.

Run it on a meter with an Oct sensor (bench-zero), at a quiet moment, with the monitor stopped (it shares the sensor):

    sudo systemctl stop noise_monitor.service
    cd ~/Documents && ./venv/bin/python3 -u tavg_test.py
    sudo systemctl start noise_monitor.service

Needs the test tone, a 40 s sound file (make_tone.wav, from Claude, or `python3 tavg_test.py --make-tone make_tone.wav`): an 80 Hz
tone that pulses 2, 4, 6 and 8 times a second in 10-second steps (swing about 19 dB if nothing smooths it out). Play it from a
speaker next to the sensor, loud enough to stand well above the street (the same Bluetooth speaker used for the 80 Hz tests).
For each averaging time the script asks you to press play and then Enter; press Enter within a second of the first pulse.

Per averaging time it prints: the value the sensor kept (a shorter one than asked for means that is its limit), how many reads
per second the Pi really managed, how often two reads in a row were identical (the sensor's own refresh limit), and for each step
the swing (5th to 95th percentile of the 80 Hz band, dB) and the pulse rate it found. At the end it puts the averaging time back
to 125 ms. Restart the monitor afterwards: it also sets 125 ms every time it starts.
"""
import argparse
import math
import os
import struct
import subprocess
import sys
import time
import wave

ADDRESS = 0x48   # replaced below by I2C_ADDRESS / I2C_BUS from the environment or the .env next to this file
BUS_NUM = 1
REG_VERSION = 0x00
REG_TAVG_H, REG_TAVG_L = 0x07, 0x08
REG_PAGE = 0x63
REG_BANDS = 0x64
N_BANDS = 27
VERSION_OCT = 0xAD
BAND_HZ = (20, 25, 31.5, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 630, 800, 1000, 1250, 1600, 2000, 2500,
           3150, 4000, 5000, 6300, 8000)
SERVICE = "noise_monitor.service"
STEPS = (2, 4, 6, 8)   # pulses per second in the tone file, 10 s each
STEP_S = 10
DEPTH = 0.8            # the tone's pulse depth: the level swings (1 + 0.8) / (1 - 0.8) = 9 times in amplitude, about 19 dB


def make_tone(path, carrier=80.0, rate=44100):
    """80 Hz tone whose loudness pulses STEPS[i] times a second for STEP_S seconds each."""
    frames = bytearray()
    for step in STEPS:
        for n in range(STEP_S * rate):
            t = n / rate
            env = (1 + DEPTH * math.sin(2 * math.pi * step * t - math.pi / 2)) / (1 + DEPTH)
            frames += struct.pack("<h", int(0.85 * 32767 * env * math.sin(2 * math.pi * carrier * t)))
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    print(f"Wrote {path}: {len(STEPS) * STEP_S} s, 80 Hz tone pulsing {', '.join(map(str, STEPS))} times a second.")


def decode(i, d):
    if d > 99:
        return None
    v = i + d / 100.0
    return v if 0.0 < v <= 140.0 else None


def read_bands(bus):
    """The 27 band levels (dB), or None. Same page-switch and block reads as the monitor's read_bands."""
    try:
        try:
            bus.write_byte_data(ADDRESS, REG_PAGE, 1)
            raw = []
            for start, length in ((REG_BANDS, 32), (REG_BANDS + 32, 2 * N_BANDS - 32)):
                raw += list(bus.read_i2c_block_data(ADDRESS, start, length))
        finally:
            bus.write_byte_data(ADDRESS, REG_PAGE, 0)
    except OSError:
        return None
    levels = [decode(raw[2 * i], raw[2 * i + 1]) for i in range(N_BANDS)]
    return None if any(v is None for v in levels) else levels


def set_tavg(bus, ms):
    bus.write_byte_data(ADDRESS, REG_PAGE, 0)
    bus.write_byte_data(ADDRESS, REG_TAVG_H, (ms >> 8) & 0xFF)
    bus.write_byte_data(ADDRESS, REG_TAVG_L, ms & 0xFF)
    time.sleep(0.2)
    return (bus.read_byte_data(ADDRESS, REG_TAVG_H) << 8) | bus.read_byte_data(ADDRESS, REG_TAVG_L)


def record(bus, seconds, interval):
    """Reads the bands every `interval` s for `seconds`; returns [(t, levels or None, read_seconds)] with t from the start."""
    out = []
    start = time.monotonic()
    k = 0
    while True:
        due = start + k * interval
        now = time.monotonic()
        if now - start >= seconds:
            break
        if due > now:
            time.sleep(due - now)
        t0 = time.monotonic()
        levels = read_bands(bus)
        t1 = time.monotonic()
        out.append((t0 - start, levels, t1 - t0))
        k = max(k + 1, int((t1 - start) / interval) + 1)   # skip ticks a slow read has already missed
    return out


def analyse(rows, band_idx, interval):
    import numpy as np
    good = [(t, lv) for t, lv, _ in rows if lv is not None]
    secs = rows[-1][0] if rows else 0
    res = {"reads_per_s": len(rows) / secs if secs else 0.0,
           "read_ms": 1000 * float(np.median([r for _, _, r in rows])) if rows else 0.0,
           "failed": len(rows) - len(good)}
    same = sum(1 for (_, a), (_, b) in zip(good, good[1:]) if a == b)
    res["identical_pct"] = 100.0 * same / max(1, len(good) - 1)
    t = np.array([g[0] for g in good])
    db = np.array([g[1][band_idx] for g in good])
    steps = []
    for i, rate in enumerate(STEPS):
        lo, hi = i * STEP_S + 1.5, (i + 1) * STEP_S - 1.5   # keep the middle 7 s of each step, so a second of misalignment is harmless
        m = (t >= lo) & (t < hi)
        if m.sum() < 20:
            steps.append((rate, None, None))
            continue
        swing = float(np.percentile(db[m], 95) - np.percentile(db[m], 5))
        grid = np.arange(lo, hi, interval)
        power = np.interp(grid, t[m], 10 ** (db[m] / 10.0))
        power = power - power.mean()
        spec = np.abs(np.fft.rfft(power * np.hanning(len(power))))
        freqs = np.fft.rfftfreq(len(power), interval)
        sel = (freqs >= 0.5) & (freqs <= 0.5 / interval)
        peak = float(freqs[sel][int(np.argmax(spec[sel]))])
        steps.append((rate, swing, peak))
    res["steps"] = steps
    return res


def _env_value(name):
    """A setting from the environment, else from the .env file next to this script (quotes stripped)."""
    if os.environ.get(name):
        return os.environ[name]
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")) as f:
            for line in f:
                line = line.strip()
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return None


def main():
    global ADDRESS, BUS_NUM
    ADDRESS = int(_env_value("I2C_ADDRESS") or str(ADDRESS), 0)
    BUS_NUM = int(_env_value("I2C_BUS") or str(BUS_NUM), 0)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tavg", default="125,62,31", help="averaging times to try, ms (default 125,62,31)")
    ap.add_argument("--interval", type=float, default=0.05, help="seconds between band reads (default 0.05 = 20 a second)")
    ap.add_argument("--band-hz", type=float, default=80, help="band to follow (default 80)")
    ap.add_argument("--make-tone", metavar="FILE", help="write the test tone file and stop")
    ap.add_argument("--address", help="sensor I2C address, e.g. 0x49 (default: I2C_ADDRESS from .env, else 0x48)")
    ap.add_argument("--bus", type=int, help="I2C bus number (default: I2C_BUS from .env, else 1)")
    ap.add_argument("--force", action="store_true", help="run even if the monitor service is running (it will clash)")
    args = ap.parse_args()
    if args.address:
        ADDRESS = int(args.address, 0)
    if args.bus is not None:
        BUS_NUM = args.bus
    if args.make_tone:
        make_tone(args.make_tone)
        return
    if not args.force:
        active = subprocess.run(["systemctl", "is-active", "--quiet", SERVICE]).returncode == 0
        if active:
            sys.exit(f"{SERVICE} is running and shares the sensor. Stop it first: sudo systemctl stop {SERVICE}")
    import smbus2
    band_idx = BAND_HZ.index(args.band_hz)
    bus = smbus2.SMBus(BUS_NUM)
    try:
        try:
            version = bus.read_byte_data(ADDRESS, REG_VERSION)
        except OSError as exc:
            sys.exit(f"No answer from the sensor at 0x{ADDRESS:02X} on I2C bus {BUS_NUM} ({exc}). "
                     f"Check where it is with: sudo i2cdetect -y {BUS_NUM}  then run again with --address 0x..")
        if version != VERSION_OCT:
            sys.exit(f"Sensor VERSION is 0x{version:02X}, not the Oct (0xAD): this test is for the Oct sensor.")
        seconds = len(STEPS) * STEP_S + 2
        results = []
        for ms in [int(x) for x in args.tavg.split(",")]:
            kept = set_tavg(bus, ms)
            print(f"\nAveraging time asked {ms} ms, sensor now reports {kept} ms" + ("" if kept == ms else "  <-- not accepted"))
            input("Press play on the tone file, then press Enter within a second of the first pulse... ")
            rows = record(bus, seconds, args.interval)
            r = analyse(rows, band_idx, args.interval)
            r["asked"], r["kept"] = ms, kept
            results.append(r)
            print(f"  {r['reads_per_s']:.1f} reads/s, {r['read_ms']:.1f} ms per read, {r['failed']} failed, "
                  f"{r['identical_pct']:.0f}% of reads identical to the one before")
            for rate, swing, peak in r["steps"]:
                if swing is None:
                    print(f"  tone {rate}/s: not enough reads")
                else:
                    print(f"  tone {rate}/s: swing {swing:.1f} dB (about 19 if nothing is smoothed), pulse seen at {peak:.1f}/s")
        print("\nSummary (swing in dB at the pulse rates " + ", ".join(f"{s}/s" for s in STEPS) + "; the tone itself swings about 19):")
        for r in results:
            sw = ", ".join("-" if s is None else f"{s:.0f}" for _, s, _ in r["steps"])
            print(f"  averaging {r['asked']} ms (kept {r['kept']}): {sw}   [{r['reads_per_s']:.0f} reads/s, "
                  f"{r['identical_pct']:.0f}% repeats]")
    finally:
        try:
            set_tavg(bus, 125)
        except OSError:
            pass
        bus.close()
        print("\nAveraging time put back to 125 ms. Start the monitor again: sudo systemctl start " + SERVICE)


if __name__ == "__main__":
    main()
