#!/usr/bin/env python3
"""Bench test for the sound sensor's power switch: switch the sensor off and on many times and check, every time, that it comes
back, that its readings are valid, and that the Pi's supply doesn't complain.

Why: the sensor's turn-on current is about 80 mA for 0.2 ms (the datasheet's inrush), and a Pi GPIO pin is meant for about 16 mA.
This runs the monitor's own switching code (SensorPower.cycle: I2C buffer off, power off 3 s, power on, settle) in a row, then
asks the Pi whether it saw an under-voltage, and asks the sensor whether it really lost power (its SCRATCH test register is
written after every open, so a sensor that still holds the value after a cycle never lost power: the I2C pull-ups are feeding it).

Run it on the meter, from the folder that holds main.py, with the monitor stopped (it owns the sensor and the power pin):

    sudo systemctl stop noise_monitor.service
    python3 bench_power_cycle.py            # 50 cycles, about 5 minutes
    sudo systemctl start noise_monitor.service

    python3 bench_power_cycle.py --cycles 10     # a quicker try

Needs SENSOR_POWER_GPIO in .env (setup.sh sets 17 on a Pi Zero). Nothing is uploaded or written: it only drives the pin, reads the
sensor and prints. Exit code 0 = every cycle passed, 1 = something failed, 2 = it could not run (monitor running, no power pin).
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time

SERVICE = "noise_monitor.service"
UNDER_VOLTAGE_BITS = 0x1 | 0x10000   # get_throttled: bit 0 under-voltage now, bit 16 under-voltage has happened since boot


def get_throttled() -> int | None:
    """The Pi's own supply report (`vcgencmd get_throttled`), or None where the tool isn't there."""
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5).stdout
        return int(out.strip().split("=")[1], 16)
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None


def service_running() -> bool:
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", SERVICE], timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def sensor_scratch(mon) -> int | None:
    """The sensor's SCRATCH test register read on a fresh bus (None if it isn't answering yet)."""
    bus = None
    try:
        bus = mon.smbus2.SMBus(mon.I2C_BUS_NUM)
        return bus.read_byte_data(mon.DEVICE_ADDRESS, mon.REG_SCRATCH)
    except OSError:
        return None
    finally:
        if bus is not None:
            try:
                bus.close()
            except Exception:
                pass


def run(mon, cycles: int, read_seconds: float = 5.0, say=print) -> dict:
    """Do `cycles` power cycles with the monitor's own SensorPower and SoundSensor (`mon` is the main module). Returns the counts."""
    sp = mon.sensor_power
    sensor = mon.SoundSensor(mon.I2C_BUS_NUM, mon.DEVICE_ADDRESS)
    res = dict(cycles=cycles, answered=0, valid=0, reset_confirmed=0, kept_power=0, undervolt=0, bands_ok=0, bands_tried=0,
               first_valid_s=[], errors=[], throttled_start=None, throttled_end=None)

    sp.power_on()
    time.sleep(mon.SENSOR_SETTLE_SECONDS + 0.2)
    sensor.open()   # writes the SCRATCH marker the cycles are checked against
    res["throttled_start"] = get_throttled()
    say(f"Sensor version 0x{sensor.version:02X}; throttle flags at the start: "
        f"{'unavailable' if res['throttled_start'] is None else hex(res['throttled_start'])}")
    sensor.close()

    try:
        for i in range(1, cycles + 1):
            sp.cycle("bench test")
            seen = sensor_scratch(mon)   # before open(), which writes the marker again
            if seen is None:
                reset = "no answer yet"
            elif seen == mon.SCRATCH_MARKER:
                reset = "KEPT ITS VALUE (did not lose power)"
                res["kept_power"] += 1
            else:
                reset = "reset confirmed"
                res["reset_confirmed"] += 1
            line = f"cycle {i}/{cycles}: "
            try:
                sensor.open()
                res["answered"] += 1
                line += "answered"
            except Exception as exc:   # the sensor never answered on the bus
                res["errors"].append(f"cycle {i}: could not open the sensor ({exc})")
                line += f"NO ANSWER ({exc})"
                say(line)
                continue
            t0 = time.monotonic()
            while True:   # at least one read, then keep trying until read_seconds is up
                got = sensor.read_fast()
                if got is not None or time.monotonic() - t0 >= read_seconds:
                    break
                time.sleep(0.25)
            if got is not None:
                res["valid"] += 1
                res["first_valid_s"].append(round(time.monotonic() - t0, 2))
                line += f", valid {got[0]:.1f} dBA / {got[1]:.1f} dBC"
            else:
                res["errors"].append(f"cycle {i}: no valid reading in {read_seconds:g} s ({sensor.last_fail})")
                line += f", NO VALID READING ({sensor.last_fail})"
            if sensor.bands_on:
                res["bands_tried"] += 1
                if sensor.read_bands() is not None:
                    res["bands_ok"] += 1
                else:
                    line += f", bands failed ({sensor.last_bands_fail})"
            sensor.close()
            thr = get_throttled()
            if thr is not None and thr & UNDER_VOLTAGE_BITS and not (res["throttled_start"] or 0) & UNDER_VOLTAGE_BITS:
                res["undervolt"] += 1
                line += f", UNDER-VOLTAGE flag {hex(thr)}"
            say(line + f", {reset}")
    finally:
        sensor.close()
        sp.power_on()   # never leave the sensor switched off
    res["throttled_end"] = get_throttled()
    return res


def verdict(res: dict, say=print) -> int:
    """Print the summary; return 0 if every cycle passed, else 1."""
    n = res["cycles"]
    problems = []
    if res["answered"] < n:
        problems.append(f"the sensor did not answer after {n - res['answered']} of {n} cycles")
    if res["valid"] < n:
        problems.append(f"{n - res['valid']} of {n} cycles gave no valid reading in time")
    if res["kept_power"]:
        problems.append(f"the sensor kept its test value through {res['kept_power']} cycles, so it did not lose power "
                        "(the I2C lines are feeding it: add the TCA4307 buffer, SENSOR_BUS_EN_GPIO)")
    if res["bands_tried"] and res["bands_ok"] < res["bands_tried"]:
        problems.append(f"bands could not be read after {res['bands_tried'] - res['bands_ok']} cycles")
    end, start = res["throttled_end"], res["throttled_start"] or 0
    if end is not None and end & UNDER_VOLTAGE_BITS and not start & UNDER_VOLTAGE_BITS:
        problems.append(f"the Pi reported an under-voltage during the test (get_throttled {hex(end)})")
    if res["undervolt"]:
        problems.append(f"under-voltage was flagged right after {res['undervolt']} cycles")
    times = res["first_valid_s"]
    say("")
    say(f"{n} power cycles: {res['answered']} answered, {res['valid']} gave a valid reading"
        + (f" (first valid reading after {min(times)} to {max(times)} s)" if times else "")
        + f", {res['reset_confirmed']} confirmed the sensor really reset.")
    if res["bands_tried"]:
        say(f"Bands read after {res['bands_ok']} of {res['bands_tried']} cycles.")
    say("Pi supply flags (get_throttled): "
        + ("unavailable" if end is None else f"{hex(res['throttled_start'] or 0)} at the start, {hex(end)} at the end")
        + ". 0x0 means no under-voltage, throttling or capping.")
    if problems:
        say("PROBLEMS:")
        for p in problems + res["errors"][:5]:
            say(f"  - {p}")
        return 1
    say("PASS: every cycle came back with valid readings and the Pi reported no under-voltage.")
    return 0


def cli(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Power-cycle the sound sensor many times and check it and the Pi's supply.")
    ap.add_argument("--cycles", type=int, default=50, help="how many power cycles (default 50)")
    ap.add_argument("--read-seconds", type=float, default=5.0, help="how long to wait for a valid reading after each cycle (default 5)")
    args = ap.parse_args(argv)
    if service_running():
        print(f"{SERVICE} is running and owns the sensor. Stop it first:  sudo systemctl stop {SERVICE}")
        return 2
    import main as mon   # the monitor's own code, so the test exercises exactly what runs in the field
    if not mon.sensor_power.enabled:
        print("No sensor power switch: set SENSOR_POWER_GPIO in .env (17 on a Pi Zero) and make sure `pinctrl` works.")
        return 2
    print(f"{args.cycles} power cycles on GPIO {mon.SENSOR_POWER_GPIO}, about {args.cycles * 6 // 60 + 1} minutes. "
          "Readings are not recorded or uploaded.")
    res = run(mon, args.cycles, args.read_seconds)
    code = verdict(res)
    print(f"Start the monitor again:  sudo systemctl start {SERVICE}")
    return code


if __name__ == "__main__":
    sys.exit(cli())
