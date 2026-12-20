"""Pulse numbers for one loud pass: how fast, how deep and how regular the beating of its low-frequency level is.

Research only. With OCT_PULSE=1 the monitor reads the 40-200 Hz bands about 40 times a second while a pass is loud and hands
the readings, as (seconds, dB) pairs, to analyse() when the pass closes. Nothing here touches the sensor.

What is measured (fixed before any data was looked at, Dec 19 2026):
  1. level      the power sum of the 40, 50, 63, 80, 100, 125, 160 and 200 Hz bands, in dB (made by the caller). Until Dec 20 2026 it
                was the 63, 80, 100, 125 and 160 Hz bands (for a few hours that day, 40-100 Hz); it widened because the strongest low
                tones of loud passes sit mostly at 40-63 Hz, and in some at 125 Hz
  2. trend      a 1-second moving average of the level, taken away, so the slow rise and fall of a vehicle driving past is not
                counted as pulsing
  3. core       only readings within 10 dB of the pass's loud end (its 95th percentile level), so the quiet tails do not count
  4. spectrum   the size of the remaining beating at every rate from 2.00 to 16.00 a second in steps of 0.25, worked out directly
                from the reading times (so uneven spacing between readings does no harm), as a peak-to-peak swing in dB
  5. numbers    pulse_hz = the rate with the biggest swing; pulse_db = that swing; pulse_share = the share of the beating energy
                (summed over all rates) that sits within 0.5 a second of pulse_hz; pulse_s = seconds of core analysed;
                pulse_spec = all 57 swings, so the numbers can be worked out another way later
Slow beating below 2 a second is the vehicle itself rising and falling and is not measured here; above 16 a second the ear hears
roughness, not separate pulses, and the sensor's own averaging smooths it away.
Random variation with no regular rate gives a pulse_share of roughly 0.1 to 0.25 and a swing under 1 dB; a steady thump gives much
more of both. Taking the 1-second trend away shrinks swings at the slowest rates (2 to 3 a second) by up to a fifth.
"""
import cmath
import math

FREQ_FIRST = 2.0
FREQ_STEP = 0.25
N_FREQS = 57                      # 2.00 ... 16.00 a second
FREQS = [FREQ_FIRST + FREQ_STEP * i for i in range(N_FREQS)]
TREND_SECONDS = 1.0               # moving average taken away
CORE_BELOW_TOP_DB = 10.0          # keep readings within this many dB of the pass's loud end
MIN_CORE_SECONDS = 2.0            # shorter than this: no numbers
MIN_READINGS = 40
MAX_READINGS = 1500               # a 30 s pass at 40 a second is 1200; more than this is a mistake
PEAK_WINDOW_SECONDS = 4.0         # the loudest stretch kept raw (pulse_peak): a vehicle is loud for only a few seconds
PEAK_MIN_READINGS = 20


def power_sum_db(levels):
    """Sum of sound levels (dB) as energy; None if there are none."""
    levels = list(levels)
    if not levels:
        return None
    return 10.0 * math.log10(sum(10.0 ** (v / 10.0) for v in levels))


def _percentile(sorted_values, p):
    k = (len(sorted_values) - 1) * p
    lo = int(math.floor(k))
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


def _trend(times, levels, half_window):
    """Mean of the readings within half_window seconds either side of each reading (time based, so uneven spacing is fine)."""
    n = len(times)
    prefix = [0.0]
    for v in levels:
        prefix.append(prefix[-1] + v)
    out = []
    lo = hi = 0
    for i in range(n):
        while times[lo] < times[i] - half_window:
            lo += 1
        while hi < n and times[hi] <= times[i] + half_window:
            hi += 1
        out.append((prefix[hi] - prefix[lo]) / (hi - lo))
    return out


def analyse(readings):
    """readings: (seconds, level dB) pairs in time order. Returns a dict with pulse_hz, pulse_db, pulse_share, pulse_s and
    pulse_spec, or None when there is too little loud signal to say anything."""
    if not readings or len(readings) < MIN_READINGS:
        return None
    readings = readings[:MAX_READINGS]
    times = [t for t, _ in readings]
    levels = [v for _, v in readings]
    if any(times[i + 1] < times[i] for i in range(len(times) - 1)):
        return None
    trend = _trend(times, levels, TREND_SECONDS / 2.0)
    top = _percentile(sorted(levels), 0.95)
    core = [(times[i], levels[i] - trend[i]) for i in range(len(times)) if levels[i] >= top - CORE_BELOW_TOP_DB]
    if len(core) < MIN_READINGS:
        return None
    gaps = sorted(core[i + 1][0] - core[i][0] for i in range(len(core) - 1))
    dt = gaps[len(gaps) // 2]
    if dt <= 0:
        return None
    core_seconds = len(core) * dt
    if core_seconds < MIN_CORE_SECONDS:
        return None
    t0 = core[0][0]
    ts = [t - t0 for t, _ in core]
    rs = [r for _, r in core]
    mean = sum(rs) / len(rs)
    rs = [r - mean for r in rs]
    # one phasor per reading at the first rate, and the step from one rate to the next; multiplied along, not recomputed
    z = [cmath.exp(-2j * math.pi * FREQ_FIRST * t) for t in ts]
    w = [cmath.exp(-2j * math.pi * FREQ_STEP * t) for t in ts]
    n = len(rs)
    swing = []
    for _ in range(N_FREQS):
        acc = sum(r * zi for r, zi in zip(rs, z))
        swing.append(2.0 * (2.0 * abs(acc) / n))          # amplitude of the best-fitting sine, doubled: peak to peak
        z = [zi * wi for zi, wi in zip(z, w)]
    peak = max(range(N_FREQS), key=lambda i: swing[i])
    energy = [s * s for s in swing]
    total = sum(energy)
    near = sum(energy[max(0, peak - 2):peak + 3])         # within 0.5 a second (two steps) of the peak
    return {
        "pulse_hz": round(FREQS[peak], 2),
        "pulse_db": round(swing[peak], 2),
        "pulse_share": round(near / total, 3) if total > 0 else 0.0,
        "pulse_s": round(core_seconds, 1),
        "pulse_spec": [round(min(s, 100.0), 2) for s in swing],
    }


def peak_window(readings, seconds=PEAK_WINDOW_SECONDS):
    """The loudest stretch of a pass, kept as raw readings so any measure can be worked out later: the window of `seconds` with the
    most sound energy in the 40-200 Hz level. Returns {"from_s": seconds from the pass's first pulse reading to the window's start,
    "ms": [each reading's time in ms from the window's start], "db": [its level, 0.1 dB]} or None (under 20 readings, or not in
    time order). A pass shorter than the window gives all of it. Needs no spacing between readings: the times are kept."""
    if not readings or len(readings) < PEAK_MIN_READINGS:
        return None
    readings = readings[:MAX_READINGS]
    times = [t for t, _ in readings]
    if any(times[i + 1] < times[i] for i in range(len(times) - 1)):
        return None
    energy = [10.0 ** (v / 10.0) for _, v in readings]
    best, best_i, best_j = -1.0, 0, 0
    total = 0.0
    i = 0
    for j in range(len(readings)):
        total += energy[j]
        while times[j] - times[i] > seconds:
            total -= energy[i]
            i += 1
        if total > best:
            best, best_i, best_j = total, i, j
    n = best_j - best_i + 1
    if n < PEAK_MIN_READINGS:
        return None
    t0 = times[best_i]
    return {
        "from_s": round(t0 - times[0], 2),
        "ms": [int(round((times[k] - t0) * 1000.0)) for k in range(best_i, best_j + 1)],
        "db": [round(readings[k][1], 1) for k in range(best_i, best_j + 1)],
    }
