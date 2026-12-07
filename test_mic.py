"""Microphone and sound-model check. Stop the monitor first (sudo systemctl stop noise_monitor.service), then:

    cd ~/Documents && ./venv/bin/python3 -u test_mic.py 2>/dev/null

Prints one line every few seconds: the sound group, whether it heard a siren, the model's top label and score, the share
of clipped samples (should stay near 0) and how many seconds the classification took. Ctrl+C to stop.
Remember to start the monitor again afterwards (sudo systemctl start noise_monitor.service).
"""
import logging
import time

from siren_detector import SirenDetector

logging.basicConfig(level=logging.INFO)
detector = SirenDetector(model_path='yamnet.tflite')
time.sleep(4)  # let the audio buffer fill

while True:
    started = time.time()
    result = detector.classify()
    if result:
        name, score = result['top'][0]
        print(time.strftime('%H:%M:%S'), result['audio_group'], 'siren=' + str(result['is_siren']),
              'top=' + name, round(score, 2), 'clip=' + str(result['labels']['clip']),
              str(round(time.time() - started, 2)) + 's', flush=True)
    time.sleep(2)
