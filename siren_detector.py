"""Emergency-siren detector: YAMNet (TFLite) on live microphone audio.

main.py calls is_siren(target_timestamp) when the sound level meter reports an exceedance. The
detector keeps ~10 s of recent microphone audio, cuts the 6 s that ended at that timestamp and
resamples it to 16 kHz. An event is a siren if YAMNet hears one over those 6 s, or if the pitch
check (siren_tone) finds a siren's sliding or stepping tone in them. The source label (car,
music...) still comes from YAMNet on the last 3 s.

classify() returns the full picture (siren score, vehicle/engine score, top classes) and the
most recent result is kept in `last_result`, so the caller can store evidence with the event.

Class indices below were checked against yamnet_class_map.csv (521 classes).
"""
import base64
import collections
import csv
import logging
import math
import os
import threading
import time

import numpy as np
import sounddevice as sd

try:
  import ai_edge_litert.interpreter as tflite
except ImportError:
  try:
    import tflite_runtime.interpreter as tflite
  except ImportError:
    import tensorflow.lite as tflite

try:  # optional (pip install scipy); a numpy fallback is used if missing
  from scipy.signal import resample_poly
except ImportError:
  resample_poly = None

log = logging.getLogger('siren')

NUM_CLASSES = 521
DEFAULT_FRAME_LEN = 15600  # 0.975 s at 16 kHz, the TF Hub TFLite YAMNet input size

# Things that actually are sirens.
SIREN_CLASS_INDICES = [
    316,  # Emergency vehicle
    317,  # Police car (siren)
    318,  # Ambulance (siren)
    319,  # Fire engine, fire truck (siren)
    390,  # Siren
    391,  # Civil defense siren
]
# Evidence that the sound is a vehicle/engine (not used for the siren decision).
VEHICLE_CLASS_INDICES = [
    300, 301, 308, 309, 310, 320, 337, 338, 342, 343, 344, 346, 347,
]
# Impulsive sounds that backfires/pops tend to land in.
IMPULSE_CLASS_INDICES = [420, 421, 428, 430, 460]

# What most likely made the sound. Each group's score is the highest score among its classes.
GROUP_CLASS_INDICES = {
    'motorcycle': [320],
    'car': [301, 308, 309],                    # Car, Car passing by, Race car (cars, SUVs and light trucks: one group)
    'truck_bus': [310, 315],                   # Truck, Bus (heavy-duty trucks and buses)
    'music': [132, 137, 157, 158, 159, 163, 211, 212, 214, 234, 236, 237, 240, 261, 269],
    'rail_air': [322, 323, 325, 326, 329, 330, 331, 332, 333, 334],
    # evidence of a vehicle or engine; scored, and counted as 'car' when no type stands out.
    # 306 Skidding, 307 Tire squeal and 487 Rumble added in labels v3 (rumble is what exhaust drone often scores as).
    'vehicle': [294, 300, 306, 307, 321, 337, 338, 342, 343, 344, 345, 346, 347, 487],
    # Loud sounds that are clearly NOT a passing vehicle. Only these keep an event out of the vehicle count at a
    # vehicle-corridor site. Engine-like classes (lawn mower, chainsaw, power tool) and pops/booms/fireworks are left
    # out on purpose: a revving bike or an exhaust backfire often scores as those.
    'not_vehicle': [0, 1, 6, 9, 10, 64, 69, 70, 71, 72, 106, 107,   # voices, crowd, dogs, birds
                    277, 279, 280, 281, 283, 285,                  # wind, wind on the microphone, thunder, rain
                    348, 352, 353, 414],                           # door, slam, knock, jackhammer
}
SPECIFIC_GROUPS = ('motorcycle', 'car', 'truck_bus', 'music', 'rail_air')
AUDIO_GROUPS = SPECIFIC_GROUPS + ('siren', 'unclear')   # the labels the monitor can give an event ('vehicle' is only a score, never a label)
LABELS_VERSION = 4   # 3: vehicle-corridor default, extra vehicle classes, 'not_vehicle' score and 'basis' field
                     # 4: siren pitch check over 6 s alongside YAMNet ('siren' field: by / yamnet / tone), 'clip' field

# Vehicle-corridor sites: monitors are placed beside arterials where passing traffic is the only regular loud source.
# There, an exceedance the model can't place is counted as a vehicle unless it clearly hears something else
# (music, a siren, train/aircraft, or a 'not_vehicle' sound scoring at least NOT_VEHICLE_MIN and beating the vehicle
# evidence). Set VEHICLE_CORRIDOR=0 in a Pi's .env for a site with other loud sources; it then behaves as before.
NOT_VEHICLE_MIN = 0.30
EVENT_FRAMES = 2  # the last ~1.5 s of the window: the second the sensor flagged, plus a little margin

# ---- optional training capture (AUDIO_CAPTURE=1). It keeps numbers describing each event's sound, never the sound itself.
NUM_EMBEDDING = 1024
CAPTURE_VERSION = 2   # 2 adds the low-frequency fingerprint (the model cannot hear below 125 Hz, so the numbers below that are kept separately)
BAND_EDGES_HZ = (22, 44, 88, 177, 355, 710, 1420, 2840, 5680, 8000)   # nine octave bands from 22 Hz to 8 kHz


def quantize(vec):
  """A vector as (base64 text, scale): 8-bit integers, about 1.4 KB for 1024 numbers. Decode: int8 * scale / 127."""
  v = np.asarray(vec, dtype=np.float32).reshape(-1)
  scale = float(np.max(np.abs(v))) or 1e-6
  q = np.clip(np.round(v / scale * 127.0), -127, 127).astype(np.int8)
  return base64.b64encode(q.tobytes()).decode('ascii'), scale


def dequantize(text, scale):
  return np.frombuffer(base64.b64decode(text), dtype=np.int8).astype(np.float32) * (scale / 127.0)


THIRD_OCTAVE_CENTERS_HZ = (20, 25, 31.5, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 630, 800, 1000, 1250, 1600, 2000,
                           2500, 3150, 4000, 5000, 6300, 8000)   # 27 bands; the last is cut off at 8 kHz (half the 16 kHz sample rate)
LF_START_HZ, LF_END_HZ, LF_STEP_HZ = 20.0, 250.0, 2.0              # the narrow low-frequency spectrum: 115 bins of 2 Hz
TRACK_RANGES_HZ = {'lf': (20.0, 250.0), 'mid': (250.0, 2000.0), 'hi': (2000.0, 8000.0)}
MIN_FINGERPRINT_SAMPLES = 3200                                     # 0.2 s: the shortest audio we will describe


def _band_db(spec, freqs, lo, hi, n):
  sel = (freqs >= lo) & (freqs < hi)
  return round(10.0 * math.log10(float(spec[sel].sum()) / n ** 2 + 1e-12), 1)


def third_octave_db(x, rate=16000):
  """Level in each of the 27 third-octave bands from 20 Hz to 8 kHz (dB relative to full scale, same scale as sound_summary)."""
  x = np.asarray(x, dtype=np.float32)
  n = len(x)
  spec = np.abs(np.fft.rfft(x * np.hanning(n))) ** 2
  freqs = np.fft.rfftfreq(n, 1.0 / rate)
  return [_band_db(spec, freqs, fc * 2 ** (-1 / 6), fc * 2 ** (1 / 6), n) for fc in THIRD_OCTAVE_CENTERS_HZ]


def lf_narrowband(x, rate=16000):
  """The low-frequency spectrum in 2 Hz steps from 20 to 250 Hz, plus its strongest line and how far that line stands above the rest."""
  x = np.asarray(x, dtype=np.float32)
  n = len(x)
  spec = np.abs(np.fft.rfft(x * np.hanning(n))) ** 2
  freqs = np.fft.rfftfreq(n, 1.0 / rate)
  edges = np.arange(LF_START_HZ, LF_END_HZ + LF_STEP_HZ / 2, LF_STEP_HZ)
  levels = np.array([_band_db(spec, freqs, a, b, n) for a, b in zip(edges[:-1], edges[1:])])
  i = int(np.argmax(levels))
  return {'levels': [float(v) for v in levels], 'peak_hz': round(float((edges[i] + edges[i + 1]) / 2), 1),
          'prominence_db': round(float(levels[i] - np.median(levels)), 1)}


def level_tracks(x, rate=16000, win_s=0.2, hop_s=0.1):
  """How loud the sound was over time in three ranges (deep rumble, middle, high), every 0.1 s: the shape of the pass-by."""
  x = np.asarray(x, dtype=np.float32)
  win, hop = int(win_s * rate), int(hop_s * rate)
  w = np.hanning(win)
  freqs = np.fft.rfftfreq(win, 1.0 / rate)
  out = {name: [] for name in TRACK_RANGES_HZ}
  for start in range(0, len(x) - win + 1, hop):
    spec = np.abs(np.fft.rfft(x[start:start + win] * w)) ** 2
    for name, (lo, hi) in TRACK_RANGES_HZ.items():
      out[name].append(_band_db(spec, freqs, lo, hi, win))
  return out


def low_frequency_fingerprint(audio, rate=16000):
  """Numbers (never audio) describing the sound below and around the 125 Hz floor of the classifier's own view of it."""
  x = np.asarray(audio, dtype=np.float32)
  if len(x) < MIN_FINGERPRINT_SAMPLES:
    return None
  last = x[-rate:]
  prev = x[-2 * rate:-rate] if len(x) >= 2 * rate else None
  nb = lf_narrowband(last, rate)
  half = rate // 2
  peaks = [lf_narrowband(x[a:a + half], rate)['peak_hz'] for a in range(len(x) % half, len(x) - half + 1, half)]
  tracks = level_tracks(x, rate)
  tracks['hop_s'] = 0.1
  return {
      'third_db': third_octave_db(last, rate),                                   # 27 bands, 20 Hz to 8 kHz, the last second
      'third_db_prev': third_octave_db(prev, rate) if prev is not None else None,  # and the second before it
      'lf_db': nb['levels'], 'lf_start_hz': LF_START_HZ, 'lf_step_hz': LF_STEP_HZ,  # 20 to 250 Hz in 2 Hz steps, the last second
      'lf_peak_hz': nb['peak_hz'], 'lf_peak_prom_db': nb['prominence_db'],         # the strongest line and how far it stands out
      'track_db': tracks,                                                         # lf / mid / hi level every 0.1 s
      'peak_hz_track': peaks,                                                     # the strongest low-frequency line every 0.5 s
  }


# ---- pulsing ("sputter"): how the loudness itself flutters, 2 to 125 times a second (research, AUDIO_PASS_CAPTURE only) ----
# Why: listening studies link fast, regular pulsing of vehicle passes with annoyance beyond loudness (Klein and Marquis-Favre 2015:
# "sputtering", 2 to 100 Hz). The 0.1 s level tracks above are too slow to see anything faster than 5 Hz.
# How: take one frequency range, follow its loudness envelope, and ask how strongly that envelope moves at each rate.
# Reading it: depth_db is the size of the flutter against the average envelope (0 = as large as the average, -20 = a tenth of it).
# ANY noise flutters at random, so depth alone does not mean "pulsing"; prom_db (how far the strongest rate stands above the rates
# around it) is what shows a regular beat. Not calibrated to any published "roughness" or "sputtering" number.
MOD_SECONDS = 2.0                                                  # the last 2 s, which end at the pass's loudest dBC
MOD_EDGES_HZ = (2, 4, 8, 16, 32, 64, 125)                          # six ranges of flutter rate
MOD_RANGES_HZ = {'lf': (40.0, 250.0), 'mid': (250.0, 2000.0), 'hi': (2000.0, 7000.0)}   # the sound whose loudness is followed


def pulsing(audio, rate=16000):
  """Numbers (never audio) for how the loudness pulses: per sound range, flutter depth in six rate ranges and the strongest rate."""
  n = int(MOD_SECONDS * rate)
  x = np.asarray(audio, dtype=np.float32)[-n:]
  if len(x) < n:
    return None
  spec = np.fft.fft(x - np.mean(x))
  freqs = np.fft.fftfreq(n, 1.0 / rate)
  win = np.hanning(n)
  mod_freqs = np.fft.rfftfreq(n, 1.0 / rate)
  out = {'seconds': MOD_SECONDS, 'edges_hz': list(MOD_EDGES_HZ)}
  ramp = np.linspace(-1.0, 1.0, n)
  for name, (lo, hi) in MOD_RANGES_HZ.items():
    env = np.abs(np.fft.ifft(np.where((freqs >= lo) & (freqs < hi), 2.0 * spec, 0.0)))   # loudness envelope (analytic signal)
    mean = float(np.mean(env))
    if mean < 1e-7:
      out[name] = None
      continue
    e = env / mean - 1.0
    e = e - ramp * float(np.dot(ramp, e) / np.dot(ramp, ramp))                              # take out the slow rise or fall of the pass
    e = e - np.average(e, weights=win)
    power = 2.0 * np.abs(np.fft.rfft(e * win)) ** 2 / (n * float(np.sum(win ** 2)))      # sums to the envelope's mean square
    depth = [round(10.0 * math.log10(float(power[(mod_freqs >= a) & (mod_freqs < b)].sum()) + 1e-9), 1)
             for a, b in zip(MOD_EDGES_HZ[:-1], MOD_EDGES_HZ[1:])]
    sel = np.where((mod_freqs >= MOD_EDGES_HZ[0]) & (mod_freqs < MOD_EDGES_HZ[-1]))[0]
    line = np.convolve(power, np.ones(3), mode='same')                                     # a steady beat spreads over 3 bins
    k = int(sel[np.argmax(line[sel])])
    f0 = float(mod_freqs[k])
    near = sel[(mod_freqs[sel] >= f0 / 2) & (mod_freqs[sel] <= f0 * 2) & (np.abs(mod_freqs[sel] - f0) > 1.5)]
    out[name] = {'depth_db': depth, 'peak_hz': round(f0, 1),
                 'prom_db': round(10.0 * math.log10((float(line[k]) + 1e-12) / (float(np.median(line[near])) + 1e-12)), 1) if len(near) else None}
  return out


def sound_summary(audio, rate=16000):
  """Level, clipping and octave-band shape of the last second of (un-normalised) audio. Numbers only."""
  x = np.asarray(audio, dtype=np.float32)[-rate:]
  if len(x) < 256:
    return None
  rms = float(np.sqrt(np.mean(x ** 2)))
  spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
  freqs = np.fft.rfftfreq(len(x), 1.0 / rate)
  bands = []
  for lo, hi in zip(BAND_EDGES_HZ[:-1], BAND_EDGES_HZ[1:]):
    sel = (freqs >= lo) & (freqs < hi)
    bands.append(round(10.0 * math.log10(float(spec[sel].sum()) / len(x) ** 2 + 1e-12), 1))
  return {
      'bands_db': bands,
      'rms_dbfs': round(20.0 * math.log10(rms + 1e-9), 1),
      'peak': round(float(np.max(np.abs(x))), 3),
      'clip_frac': round(float(np.mean(np.abs(x) >= 0.98)), 4),
  }

# ---- siren tone check (labels v4) ----------------------------------------------------------------------------------
# YAMNet often misses a siren that is right next to the monitor: on Oct 18 2026 an ambulance passing meter-01 at 95.9 dBA
# scored 0.005 on every siren class (top classes: Rumble, Sound effect). Up close the siren is mixed with the vehicle's
# engine and the microphone may clip, and the model no longer recognizes it. The siren's tone is still there, though: one
# loud pitch between about 450 and 2,000 Hz that stands far above everything else nearby and slides (wail, yelp) or
# steps (hi-lo) between pitches. This check looks for exactly that in the raw audio, without the model.
# What it rules out: engines (a comb of many similar harmonics, so no single pitch stands out), a car horn or brake
# squeal (one steady pitch: it doesn't move 150 Hz), rumble and tire noise (broadband, no pitch).
TONE_BAND_HZ = (450.0, 2000.0)   # where siren fundamentals sit (US wail ~ 700-1,600 Hz, hi-lo ~ 650/950 Hz)
TONE_WIN = 512                   # 32 ms at 16 kHz (short enough to follow a fast yelp)
TONE_HOP = 256
TONE_DOMINANCE_DB = 10.0         # the pitch must beat everything else in the band (except its own harmonics) by this much
TONE_MIN_FRAC = 0.40             # ...in at least this share of the window (engine noise can mask the siren for moments)
TONE_MIN_RANGE_HZ = 150.0        # and its pitch must move at least this far (a horn with Doppler moves ~40 Hz)
TONE_MIN_SMOOTH = 0.80           # most steps between tonal frames must be small (< 20%): a real sweep or step, not jumping noise
SIREN_SECONDS = 6                # audio kept per event for the siren check (a wail cycle is 4-6 s); the source label still uses 3 s


def _peak_excluded(f, freqs):
  """Bins to ignore when asking whether the pitch at f stands out: f itself and its simple harmonic relatives."""
  mask = np.zeros(len(freqs), dtype=bool)
  for mult in (0.5, 1.0 / 3.0, 1.0, 2.0, 3.0):
    c = f * mult
    mask |= np.abs(freqs - c) <= max(80.0, 0.10 * c)
  return mask


def siren_tone(audio, rate=16000):
  """Look for a siren's pitch in raw audio. Returns a dict of numbers (never audio); 'is_siren' is the verdict."""
  x = np.asarray(audio, dtype=np.float32)
  out = {'is_siren': False, 'tonal_frac': 0.0, 'range_hz': 0.0, 'smooth': 0.0, 'f_lo': None, 'f_hi': None,
         'seconds': round(len(x) / rate, 1)}
  if len(x) < rate:   # under a second: nothing to judge
    return out
  w = np.hanning(TONE_WIN).astype(np.float32)
  freqs = np.fft.rfftfreq(TONE_WIN, 1.0 / rate)
  band = np.where((freqs >= TONE_BAND_HZ[0]) & (freqs <= TONE_BAND_HZ[1]))[0]
  wide = (freqs >= 300.0) & (freqs <= 4000.0)
  n_frames = 1 + (len(x) - TONE_WIN) // TONE_HOP
  idx = np.arange(TONE_WIN)[None, :] + TONE_HOP * np.arange(n_frames)[:, None]
  spec_db = 10.0 * np.log10(np.abs(np.fft.rfft(x[idx] * w, axis=1)) ** 2 + 1e-12)

  pitches = np.full(n_frames, np.nan)
  for i in range(n_frames):
    s = spec_db[i]
    k = band[int(np.argmax(s[band]))]
    if 0 < k < len(s) - 1:   # parabolic interpolation for a finer pitch
      a, b, c = s[k - 1], s[k], s[k + 1]
      d = 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) != 0 else 0.0
      f = (k + float(np.clip(d, -0.5, 0.5))) * rate / TONE_WIN
    else:
      f = freqs[k]
    rest = wide & ~_peak_excluded(f, freqs)
    if rest.any() and s[k] - s[rest].max() >= TONE_DOMINANCE_DB:
      pitches[i] = f

  tonal = ~np.isnan(pitches)
  out['tonal_frac'] = round(float(tonal.mean()), 3)
  if tonal.sum() < 8:
    return out
  p = pitches[tonal]
  # smooth the pitch track a little (median of 5) so a stray frame doesn't stretch the range
  sm = np.array([np.median(p[max(0, j - 2):j + 3]) for j in range(len(p))])
  lo, hi = np.percentile(sm, 5), np.percentile(sm, 95)
  steps = np.abs(np.diff(p)) / p[:-1]
  out.update(range_hz=round(float(hi - lo), 1), f_lo=round(float(lo)), f_hi=round(float(hi)),
             smooth=round(float(np.mean(steps < 0.20)), 3))
  out['is_siren'] = bool(out['tonal_frac'] >= TONE_MIN_FRAC and out['range_hz'] >= TONE_MIN_RANGE_HZ
                         and out['smooth'] >= TONE_MIN_SMOOTH)
  return out


VEHICLE_TYPE_GROUPS = ('motorcycle', 'car', 'truck_bus')
OTHER_SOURCE_GROUPS = ('music', 'rail_air')


def group_scores(scores):
  """Highest class score inside each source group."""
  return {g: float(max(scores[i] for i in idx)) for g, idx in GROUP_CLASS_INDICES.items()}


def pick_audio_group(gscores, vehicle_type_min=0.05, vehicle_min=0.10, other_min=0.15,
                     corridor=False, not_vehicle_min=NOT_VEHICLE_MIN):
  """Which kind of source made the event, from the group scores of the loudest frames. Returns (group, basis).

  A vehicle type (motorcycle, car, truck or bus) is named when it scores at least vehicle_type_min,
  and the highest one wins. Music and train/aircraft need the higher other_min and must beat the best
  vehicle type, because naming them takes the event out of a vehicle-noise count. If no type is clear
  but the model hears a vehicle or engine (vehicle_min) the event is a 'car' (cars, SUVs, light trucks and
  vehicles of unclear type are one group). basis is 'model' for all of these.

  Otherwise, at a vehicle-corridor site (corridor=True) the event is a 'car' with basis 'site', unless a clearly
  non-vehicle sound (voices, dogs, weather, doors...) scores at least not_vehicle_min and beats every vehicle score.
  Everywhere else, and in that exception, it is 'unclear'.
  """
  best_v = max(VEHICLE_TYPE_GROUPS, key=lambda g: gscores[g])
  best_n = max(OTHER_SOURCE_GROUPS, key=lambda g: gscores[g])
  if gscores[best_n] >= other_min and gscores[best_n] > gscores[best_v]:
    return best_n, 'model'
  if gscores[best_v] >= vehicle_type_min:
    return best_v, 'model'
  if gscores['vehicle'] >= vehicle_min:
    return 'car', 'model'
  if corridor:
    nv = gscores.get('not_vehicle', 0.0)
    if not (nv >= not_vehicle_min and nv > max(gscores[best_v], gscores['vehicle'])):
      return 'car', 'site'
  return 'unclear', 'model'

# Names for the classes above, so logs are readable without the CSV.
BUILTIN_CLASS_NAMES = {
    300: 'Motor vehicle (road)', 301: 'Car', 308: 'Car passing by',
    309: 'Race car, auto racing', 310: 'Truck', 316: 'Emergency vehicle',
    317: 'Police car (siren)', 318: 'Ambulance (siren)',
    319: 'Fire engine, fire truck (siren)', 320: 'Motorcycle', 337: 'Engine',
    338: 'Light engine (high frequency)', 342: 'Medium engine (mid frequency)',
    343: 'Heavy engine (low frequency)', 344: 'Engine knocking', 346: 'Idling',
    347: 'Accelerating, revving, vroom', 390: 'Siren', 391: 'Civil defense siren',
    420: 'Explosion', 421: 'Gunshot, gunfire', 428: 'Burst, pop', 430: 'Boom',
    460: 'Bang',
    294: 'Vehicle', 315: 'Bus', 321: 'Traffic noise, roadway noise', 345: 'Engine starting',
    322: 'Rail transport', 323: 'Train', 325: 'Train horn', 326: 'Railroad car, train wagon',
    329: 'Aircraft', 330: 'Aircraft engine', 331: 'Jet engine', 332: 'Propeller, airscrew',
    333: 'Helicopter', 334: 'Fixed-wing aircraft, airplane',
    132: 'Music', 137: 'Bass guitar', 157: 'Drum kit', 158: 'Drum machine', 159: 'Drum',
    163: 'Bass drum', 211: 'Pop music', 212: 'Hip hop music', 214: 'Rock music',
    234: 'Electronic music', 236: 'Techno', 237: 'Dubstep', 240: 'Electronic dance music',
    261: 'Song', 269: 'Dance music',
}


class SirenDetector:

  def __init__(
      self,
      model_path='yamnet.tflite',
      target_sample_rate=16000,
      hw_sample_rate=None,  # None = use the microphone's native rate
      buffer_seconds=3,
      siren_threshold=0.20,
      group_min_score=0.05,  # a vehicle type (motorcycle, car, truck/bus) needs at least this score
      vehicle_min_score=0.10,  # 'a vehicle or engine' without a clear type
      other_min_score=0.15,  # music or train/aircraft: stricter, because it excludes the event
      normalize=False,
      frame_aggregate='mean',  # 'mean' (steady sirens) or 'max' (more sensitive)
      device=None,  # sounddevice name/index; falls back to $AUDIO_DEVICE
      blocksize=2048,
      retain_seconds=10,
      capture_features=None,  # True: also return numbers describing each event's sound for training (None = $AUDIO_CAPTURE == '1')
      vehicle_corridor=None,  # True: unplaced events count as vehicles (see NOT_VEHICLE_MIN). None = $VEHICLE_CORRIDOR, default on
  ):
    self.target_sample_rate = target_sample_rate
    self.requested_rate = hw_sample_rate
    self.hw_sample_rate = hw_sample_rate or 48000  # replaced by the real rate on open
    self.buffer_seconds = buffer_seconds
    self.buffer_size = target_sample_rate * buffer_seconds
    self.siren_threshold = siren_threshold
    self.group_min_score = group_min_score
    self.vehicle_min_score = vehicle_min_score
    self.other_min_score = other_min_score
    self.normalize = normalize
    self.frame_aggregate = frame_aggregate
    self.blocksize = blocksize
    self.retain_seconds = retain_seconds
    self.capture_features = (os.getenv('AUDIO_CAPTURE', '0') == '1') if capture_features is None else bool(capture_features)
    self.vehicle_corridor = (os.getenv('VEHICLE_CORRIDOR', '1') != '0') if vehicle_corridor is None else bool(vehicle_corridor)
    self.not_vehicle_min = NOT_VEHICLE_MIN
    self.siren_seconds = max(buffer_seconds, min(SIREN_SECONDS, retain_seconds - 2))   # the live buffer keeps retain_seconds

    if device is None:
      device = os.getenv('AUDIO_DEVICE') or None
    if isinstance(device, str) and device.isdigit():
      device = int(device)
    self.device = device

    self.lock = threading.Lock()  # guards audio_chunks only
    self._infer_lock = threading.Lock()  # the TFLite interpreter is not thread-safe
    self.audio_chunks = collections.deque()
    self.stream = None
    self._last_chunk_time = 0.0
    self._last_open_attempt = 0.0
    self._status_events = 0
    self._reported_status_events = 0
    self.last_result = None

    self.class_names = dict(BUILTIN_CLASS_NAMES)
    self._load_class_map(os.path.join(os.path.dirname(os.path.abspath(model_path)), 'yamnet_class_map.csv'))

    self.model_loaded = False
    try:
      self._load_model(model_path)
      self.model_loaded = True
      log.info('YAMNet loaded (frame length %d samples).', self.frame_len)
    except Exception as e:
      log.error('Failed to load YAMNet model: %s', e)

    self._open_stream()

  # ---------------------------------------------------------------- model --

  def _load_class_map(self, path):
    try:
      with open(path, newline='') as f:
        for row in csv.DictReader(f):
          self.class_names[int(row['index'])] = row['display_name']
    except (OSError, KeyError, ValueError):
      pass  # optional; built-in names still cover the classes we care about

  def _class_name(self, idx):
    return self.class_names.get(int(idx), f'class_{int(idx)}')

  def _load_model(self, model_path):
    self.interpreter = tflite.Interpreter(model_path=model_path, num_threads=2)
    self.interpreter.allocate_tensors()

    detail = self.interpreter.get_input_details()[0]
    self._in_index = detail['index']
    shape = [int(s) for s in detail['shape']]
    self._in_rank = len(shape)
    self.frame_len = shape[-1] if shape[-1] > 1 else DEFAULT_FRAME_LEN
    if shape[-1] != self.frame_len:  # dynamic-length model: pin it to one frame
      new_shape = [1, self.frame_len] if self._in_rank > 1 else [self.frame_len]
      self.interpreter.resize_tensor_input(self._in_index, new_shape)
      self.interpreter.allocate_tensors()

    # The Hub TFLite model has several outputs (scores, embeddings, spectrogram) and their
    # order is not guaranteed, so pick the one that is 521 classes wide.
    self._scores_index = None
    outputs = self.interpreter.get_output_details()
    for out in outputs:
      if int(out['shape'][-1]) == NUM_CLASSES:
        self._scores_index = out['index']
        break
    if self._scores_index is None:
      log.warning('No %d-wide output found; using output 0.', NUM_CLASSES)
      self._scores_index = outputs[0]['index']

    # Only some YAMNet builds also output the 1024-number embedding. Training capture uses it when there, the 521 scores if not.
    self._embed_index = None
    for out in outputs:
      if int(out['shape'][-1]) == NUM_EMBEDDING:
        self._embed_index = out['index']
        break

    self.hop = self.frame_len // 2

  def _infer(self, frame, want_embedding=False):
    x = frame.astype(np.float32)
    if self._in_rank > 1:
      x = x.reshape(1, -1)
    self.interpreter.set_tensor(self._in_index, x)
    self.interpreter.invoke()
    out = np.asarray(self.interpreter.get_tensor(self._scores_index))
    if out.shape[-1] != NUM_CLASSES:
      raise RuntimeError(f'unexpected scores shape {out.shape}')
    scores = out.reshape(-1, NUM_CLASSES).mean(axis=0)
    if not want_embedding:
      return scores
    emb = None
    if self._embed_index is not None:
      emb = np.asarray(self.interpreter.get_tensor(self._embed_index)).reshape(-1, NUM_EMBEDDING).mean(axis=0)
    return scores, emb

  # ---------------------------------------------------------------- audio --

  def _open_stream(self):
    """Open the microphone, trying its native rate first. Returns True on success."""
    self._last_open_attempt = time.time()
    self._close_stream()

    candidates = []
    if self.requested_rate:
      candidates.append(int(self.requested_rate))
    else:
      try:
        candidates.append(int(sd.query_devices(self.device, 'input')['default_samplerate']))
      except Exception:
        pass
      candidates += [48000, 44100, 16000]

    last_error = None
    for rate in dict.fromkeys(candidates):  # de-duplicated, order kept
      try:
        stream = sd.InputStream(
            device=self.device,
            channels=1,
            samplerate=rate,
            dtype='float32',
            blocksize=self.blocksize,
            callback=self._audio_callback,
        )
        stream.start()
      except Exception as e:
        last_error = e
        continue
      with self.lock:
        self.hw_sample_rate = rate
        maxlen = int(self.retain_seconds * rate / self.blocksize) + 4
        self.audio_chunks = collections.deque(maxlen=maxlen)
      self._last_chunk_time = time.time()
      self.stream = stream
      log.info('Audio stream started at %d Hz.', rate)
      return True

    log.error('Failed to open audio stream: %s', last_error)
    return False

  def _close_stream(self):
    if self.stream is not None:
      try:
        self.stream.stop()
        self.stream.close()
      except Exception:
        pass
      self.stream = None

  def close(self):
    self._close_stream()

  def _ensure_stream(self):
    """Reopen the microphone if it stopped or went silent (e.g. USB mic unplugged)."""
    healthy = (
        self.stream is not None
        and self.stream.active
        and time.time() - self._last_chunk_time < 3.0
    )
    if healthy:
      return True
    if time.time() - self._last_open_attempt < 30.0:
      return False
    log.warning('Audio stream unhealthy; reopening.')
    return self._open_stream()

  def _audio_callback(self, indata, frames, time_info, status):
    # Keep this fast: no printing, no heavy work, hold the lock only to append.
    if status:
      self._status_events += 1
    now = time.time()
    chunk = indata[:, 0].copy()
    with self.lock:
      self.audio_chunks.append((now, chunk))
    self._last_chunk_time = now

  def _resample(self, samples: np.ndarray) -> np.ndarray:
    src, dst = self.hw_sample_rate, self.target_sample_rate
    if src == dst:
      return samples.astype(np.float32, copy=False)

    if resample_poly is not None:
      g = math.gcd(src, dst)
      return resample_poly(samples, dst // g, src // g).astype(np.float32)

    # numpy fallback: low-pass below the target Nyquist first, otherwise everything above
    # 8 kHz folds back into the 0-8 kHz band YAMNet listens to.
    if dst < src:
      taps = 161
      cutoff = 0.44 * dst / src  # cycles per sample
      n = np.arange(taps) - (taps - 1) / 2
      h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.blackman(taps)
      h /= h.sum()
      samples = np.convolve(samples, h, mode='same')
    target_length = int(len(samples) * dst / src)
    positions = np.arange(target_length) * (src / dst)
    return np.interp(positions, np.arange(len(samples)), samples).astype(np.float32)

  def get_aligned_audio_buffer(self, target_timestamp=None, seconds=None):
    """Up to `seconds` (default buffer_seconds) of 16 kHz audio ending at target_timestamp (None if no audio).

    Shorter than asked right after start-up; it is never zero-padded, because padding
    with silence would dilute the scores.
    """
    if target_timestamp is None:
      target_timestamp = time.time()
    seconds = seconds or self.buffer_seconds
    start_time = target_timestamp - seconds

    with self.lock:  # copy references only; resample outside the lock so audio isn't blocked
      rate = self.hw_sample_rate
      selected = [
          chunk
          for end, chunk in self.audio_chunks
          if end >= start_time and end - len(chunk) / rate <= target_timestamp
      ]
    if not selected:
      return None

    audio = self._resample(np.concatenate(selected))
    return audio[-int(seconds * self.target_sample_rate):]

  def _frames(self, audio):
    """Overlapping YAMNet-sized frames, aligned so the newest audio is always covered."""
    last = len(audio) - self.frame_len
    starts = list(range(last, -1, -self.hop))[::-1]
    return [audio[s:s + self.frame_len] for s in starts]

  # ------------------------------------------------------------ inference --

  def snapshot_audio(self, target_timestamp=None):
    """The audio that ended at target_timestamp, copied, to classify later (the live buffer only keeps ~10 s). None if not ready."""
    if not self.model_loaded:
      return None
    audio = self.get_aligned_audio_buffer(target_timestamp, self.siren_seconds)
    if audio is None or len(audio) < self.frame_len:
      return None
    return np.array(audio, dtype=np.float32, copy=True)

  def classify(self, target_timestamp=None, audio=None):
    """Classify the audio ending at target_timestamp (or the `audio` given, from snapshot_audio). Returns a dict, or None if not ready."""
    if not self.model_loaded:
      return None
    self._ensure_stream()

    if self._status_events != self._reported_status_events:
      log.warning('Audio input reported %d over/underflow event(s).',
                  self._status_events - self._reported_status_events)
      self._reported_status_events = self._status_events

    if audio is None:
      audio = self.get_aligned_audio_buffer(target_timestamp, self.siren_seconds)
    if audio is None or len(audio) < self.frame_len:
      return None

    # The siren checks look at up to siren_seconds (a wail cycle is 4-6 s); the source label still uses the last 3 s.
    siren_audio = audio
    audio = audio[-self.buffer_size:]
    raw_audio = audio  # what the microphone actually gave us (the capture reports its level and clipping)
    try:
      tone = siren_tone(siren_audio, self.target_sample_rate)
    except Exception as e:   # the tone check is an extra: never let it cost the classification
      log.warning('Siren tone check failed: %s', e)
      tone = {'is_siren': False}
    clip_frac = round(float(np.mean(np.abs(siren_audio) >= 0.98)), 4)
    if self.normalize:  # optional: stretch quiet audio to full scale
      peak = float(np.max(np.abs(audio)))
      if peak > 1e-4:
        audio = audio / peak

    per_frame_features = None
    try:
      with self._infer_lock:
        if self.capture_features:
          pairs = [self._infer(f, want_embedding=True) for f in self._frames(audio)]
          per_frame = np.stack([sc for sc, _ in pairs])
          if all(em is not None for _, em in pairs):
            per_frame_features = ('embedding', np.stack([em for _, em in pairs]))
          else:
            per_frame_features = ('scores', per_frame)
        else:
          per_frame = np.stack([self._infer(f) for f in self._frames(audio)])
      # YAMNet's view of the earlier seconds, for the siren decision only (the last 3 s were scored above)
      extra = siren_audio[:len(siren_audio) - len(audio)]
      extra_frames = [extra[s:s + self.frame_len] for s in range(0, len(extra) - self.frame_len + 1, self.hop)]
      with self._infer_lock:
        early = np.stack([self._infer(f) for f in extra_frames]) if extra_frames else np.zeros((0, NUM_CLASSES))
    except Exception as e:
      log.error('Inference failed: %s', e)
      return None

    # Vehicles and pops are brief, so they are judged on the loudest of the frames around the event: averaging over
    # 3 s dilutes a pass-by 3 to 1.
    scores = per_frame.max(axis=0) if self.frame_aggregate == 'max' else per_frame.mean(axis=0)
    event_peak = per_frame[-EVENT_FRAMES:].max(axis=0)

    def best(indices, arr):
      idx = indices[int(np.argmax(arr[indices]))]
      return float(arr[idx]), self._class_name(idx)

    # Sirens are judged over the whole siren window. YAMNet spreads a siren across several classes (Siren, Ambulance,
    # Emergency vehicle...), so each frame counts its best siren class; then the window average, or two strong frames.
    all_frames = np.concatenate([early, per_frame]) if len(early) else per_frame
    siren_per_frame = all_frames[:, SIREN_CLASS_INDICES].max(axis=1)
    siren_conf = float(siren_per_frame.mean())
    _, siren_class = best(SIREN_CLASS_INDICES, all_frames.mean(axis=0))
    yamnet_siren = siren_conf >= self.siren_threshold or int((siren_per_frame >= 2 * self.siren_threshold).sum()) >= 2
    tone_siren = bool(tone.get('is_siren'))
    if tone_siren and not yamnet_siren:
      siren_class = 'Siren (tone)'
    vehicle_conf, vehicle_class = best(VEHICLE_CLASS_INDICES, event_peak)
    impulse_conf, impulse_class = best(IMPULSE_CLASS_INDICES, event_peak)
    top = [(self._class_name(i), round(float(event_peak[i]), 3)) for i in np.argsort(event_peak)[::-1][:5]]
    gmean = group_scores(scores)
    gpeak = group_scores(event_peak)
    is_siren = yamnet_siren or tone_siren
    siren_by = 'both' if (yamnet_siren and tone_siren) else 'yamnet' if yamnet_siren else 'tone' if tone_siren else None
    audio_group, basis = ('siren', 'model') if is_siren else pick_audio_group(
        gpeak, self.group_min_score, self.vehicle_min_score, self.other_min_score,
        corridor=self.vehicle_corridor, not_vehicle_min=self.not_vehicle_min)
    labels = {
        'v': LABELS_VERSION,
        'model': 'yamnet',
        'basis': basis,   # 'model': the model heard it; 'site': counted as a vehicle because of where the monitor is
        'scores': dict({g: round(v, 3) for g, v in gmean.items()},
                       siren=round(siren_conf, 3), impulse=round(impulse_conf, 3)),   # window average (impulse: loudest frame)
        'peak': {g: round(v, 3) for g, v in gpeak.items()},                              # loudest frame near the event
        'top': [[name, score] for name, score in top],
        # how the siren decision was made: by YAMNet, by the pitch check, both, or neither (None); numbers only
        'siren': {'by': siren_by, 'yamnet': round(siren_conf, 3),
                  'tone': {k: v for k, v in tone.items() if k != 'is_siren'}},
        'clip': clip_frac,   # share of samples at full scale: a clipping microphone confuses the model
    }

    result = {
        'is_siren': is_siren,
        'audio_group': audio_group,
        'labels': labels,
        'siren_confidence': siren_conf,
        'siren_class': siren_class,
        'vehicle_confidence': vehicle_conf,
        'vehicle_class': vehicle_class,
        'impulse_confidence': impulse_conf,
        'impulse_class': impulse_class,
        'top': top,
        'frames': len(per_frame),
        'audio_seconds': round(len(audio) / self.target_sample_rate, 2),
        'siren_by': siren_by,
        'siren_tone': tone,
    }
    if self.capture_features and per_frame_features is not None:
      try:
        result['capture'] = self._make_capture(raw_audio, *per_frame_features, audio_group, labels)
      except Exception as e:  # never let training capture disturb the real classification
        log.warning('Training capture failed: %s', e)
    self.last_result = result
    log.info(
        'siren=%.2f (%s) vehicle=%.2f (%s) impulse=%.2f (%s) -> %s, audio=%s '
        '(peak: motorcycle %.2f, car %.2f, truck/bus %.2f, vehicle %.2f) | top: %s',
        siren_conf, siren_class, vehicle_conf, vehicle_class, impulse_conf, impulse_class,
        ('SIREN by ' + siren_by) if is_siren else 'not siren', audio_group + (' (site default)' if basis == 'site' else ''),
        gpeak['motorcycle'], gpeak['car'], gpeak['truck_bus'], gpeak['vehicle'], top,
    )
    return result

  def _make_capture(self, raw_audio, kind, frames, audio_group, labels):
    """Numbers describing this event's sound, for training a better classifier. The audio itself is never kept."""
    frames = np.asarray(frames, dtype=np.float32)
    parts = {'mean': frames.mean(axis=0), 'last': frames[-1]}
    if len(frames) > 1:
      parts['prev'] = frames[-2]
    features, scales = {}, {}
    for name, vec in parts.items():
      features[name], scales[name] = quantize(vec)
    summary = sound_summary(raw_audio, self.target_sample_rate) or {}
    try:
      lowfreq = low_frequency_fingerprint(raw_audio, self.target_sample_rate)
    except Exception as e:  # the fingerprint is an extra: its failure must not cost the rest of the capture
      log.warning('Low-frequency fingerprint failed: %s', e)
      lowfreq = None
    return {
        'v': CAPTURE_VERSION,
        'feature_kind': kind,                       # 'embedding' (1024 numbers) or 'scores' (the 521 class scores)
        'feature_dim': int(frames.shape[-1]),
        'frames': int(len(frames)),
        'features': features,                       # base64 of 8-bit numbers, one entry per part
        'scales': {k: round(v, 6) for k, v in scales.items()},
        'audio_group': audio_group,                 # what the monitor guessed at the time
        'peak_scores': labels.get('peak') if labels else None,
        'lowfreq': lowfreq,
        **summary,
    }

  def is_siren(self, target_timestamp=None) -> bool:
    result = self.classify(target_timestamp)
    return bool(result and result['is_siren'])
