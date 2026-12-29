#!/usr/bin/env python3
"""Take test shots at a range of exposure times, for judging motion blur.

Needs the camera to itself:  sudo bash exposure_test.sh  (stops and restarts
the capture service). Saves to /var/lib/conveyor-cam/tests/<date_time>/ where
the web gallery shows them under "Exposure tests".

Exposure is in UVC units of 100 microseconds: 1 = 0.1 ms, 10 = 1 ms, 100 = 10 ms.
"""
import glob
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import cv2

TESTS = Path(os.environ.get("TEST_DIR", "/var/lib/conveyor-cam/tests"))
# Default: 0.1 ms, then 0.2 ms steps up to 2 ms, then 5, 10 and 20 ms
# Exposures can also be given as arguments: exposure_test.py 200 220 240
EXPOSURES = [int(x) for x in (sys.argv[1:] or os.environ.get(
    "TEST_EXPOSURES", "1 " + " ".join(str(e) for e in range(2, 21, 2)) + " 50 100 200").split())]
GAINS = [int(x) for x in os.environ.get("TEST_GAINS", "128 150 185").split()]
SHOTS = int(os.environ.get("TEST_SHOTS", "4"))      # per setting, to catch the belt moving
GAP = float(os.environ.get("TEST_GAP", "0.5"))      # seconds between shots


def ctl(dev, **kv):
    args = ",".join(f"{k}={v}" for k, v in kv.items())
    subprocess.run(["v4l2-ctl", "-d", dev, "-c", args], check=True)


def fresh(cap, n=6):
    """Drop buffered frames so the next one uses the new settings."""
    for _ in range(n):
        cap.grab()
    ok, frame = cap.read()
    return frame if ok else None


def main():
    devs = sorted(glob.glob("/dev/v4l/by-id/*-video-index0")) or ["/dev/video0"]
    dev = devs[0]
    cap = cv2.VideoCapture(dev, cv2.CAP_V4L2)
    if not cap.isOpened():
        sys.exit(f"cannot open {dev} (is conveyor-cam still running?)")
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1200)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    run = TESTS / datetime.now().strftime("%Y-%m-%d_%H%M%S")
    run.mkdir(parents=True)
    print(f"saving to {run}")

    def shoot(label):
        for i in range(SHOTS):
            frame = fresh(cap)
            if frame is not None:
                name = f"{label}_{i + 1}.jpg"
                cv2.imwrite(str(run / name), frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
                print(" ", name, f"brightness {frame.mean():.0f}")
            time.sleep(GAP)

    try:
        # Baseline: what the camera does now (auto exposure)
        ctl(dev, auto_exposure=3, gain=128)
        time.sleep(1.5)
        fresh(cap, 15)  # let auto exposure settle
        shoot("auto_g128")

        ctl(dev, auto_exposure=1)
        for gain in GAINS:
            for e in EXPOSURES:
                ctl(dev, gain=gain, exposure_time_absolute=e)
                shoot(f"e{e:05d}_g{gain}")
    finally:
        ctl(dev, auto_exposure=3, gain=128)  # back to defaults for the service
        cap.release()
    print("done")


if __name__ == "__main__":
    main()
