#!/usr/bin/env python3
"""Conveyor belt camera: saves 2 JPEGs/second while the belt is moving.

Belt movement is detected by comparing consecutive frames. Settings come from
environment variables (see /etc/default/conveyor-cam). Run with --debug to
print the motion score of every frame, to tune MOTION_THRESHOLD.
"""
import glob
import logging
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

import cv2

E = os.environ.get
FPS = float(E("FPS", "2"))
OUT_DIR = Path(E("OUT_DIR", "/var/lib/conveyor-cam/images"))
WIDTH, HEIGHT = int(E("WIDTH", "1920")), int(E("HEIGHT", "1200"))
EXPOSURE = E("EXPOSURE", "")            # manual exposure (driver units); empty = auto
JPEG_QUALITY = int(E("JPEG_QUALITY", "90"))
MOTION_THRESHOLD = float(E("MOTION_THRESHOLD", "4.0"))  # mean pixel diff 0-255
START_FRAMES = int(E("START_FRAMES", "2"))   # moving frames in a row before recording
STOP_FRAMES = int(E("STOP_FRAMES", "6"))     # still frames in a row before stopping
MIN_FREE_GB = float(E("MIN_FREE_GB", "5"))
DEBUG = "--debug" in sys.argv

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.info


def find_camera():
    """Prefer stable /dev/v4l/by-id names, so it works on any USB port."""
    for dev in sorted(glob.glob("/dev/v4l/by-id/*-video-index0")) + ["/dev/video0"]:
        if os.path.exists(dev):
            return dev
    return None


def open_camera():
    while True:
        dev = find_camera()
        if dev:
            cap = cv2.VideoCapture(dev, cv2.CAP_V4L2)
            if cap.isOpened():
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, WIDTH)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, HEIGHT)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                if EXPOSURE:
                    cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)  # 1 = manual on V4L2
                    cap.set(cv2.CAP_PROP_EXPOSURE, float(EXPOSURE))
                w, h = cap.get(cv2.CAP_PROP_FRAME_WIDTH), cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
                log(f"camera {dev} open at {w:.0f}x{h:.0f}")
                return cap
        log("waiting for camera...")
        time.sleep(3)


def small_gray(frame):
    g = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    g = cv2.resize(g, (160, 100), interpolation=cv2.INTER_AREA)
    return cv2.GaussianBlur(g, (5, 5), 0)


def free_space():
    """Delete the oldest images until MIN_FREE_GB is free."""
    while shutil.disk_usage(OUT_DIR).free / 1e9 < MIN_FREE_GB:
        days = sorted(d for d in OUT_DIR.iterdir() if d.is_dir())
        if not days:
            return
        files = sorted(days[0].glob("*.jpg"))
        if not files:
            days[0].rmdir()
            continue
        for f in files[:500]:
            f.unlink()
        log(f"disk low, deleted {min(len(files), 500)} old images from {days[0].name}")


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cap = open_camera()
    prev, moving, run = None, False, 0
    period, next_t, saved = 1.0 / FPS, time.monotonic(), 0

    while True:
        # Keep grabbing so the frame we keep is fresh, not stale from the buffer
        if not cap.grab():
            log("camera lost, reconnecting")
            cap.release()
            cap = open_camera()
            prev = None
            continue
        now = time.monotonic()
        if now < next_t:
            continue
        next_t = max(next_t + period, now)
        ok, frame = cap.retrieve()
        if not ok:
            continue

        g = small_gray(frame)
        score = float(cv2.absdiff(g, prev).mean()) if prev is not None else 0.0
        prev = g
        is_motion = score > MOTION_THRESHOLD

        # hysteresis: avoid flicker between running/stopped
        run = run + 1 if is_motion != moving else 0
        if run >= (START_FRAMES if not moving else STOP_FRAMES):
            moving, run = not moving, 0
            log(f"belt {'RUNNING' if moving else 'STOPPED'} (score {score:.1f})")
        if DEBUG:
            print(f"score {score:6.2f} {'REC' if moving else '-'}", flush=True)

        if moving:
            ts = datetime.now()
            day = OUT_DIR / ts.strftime("%Y-%m-%d")
            day.mkdir(exist_ok=True)
            cv2.imwrite(str(day / ts.strftime("%H%M%S_%f")[:-3]) + ".jpg", frame,
                        [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
            saved += 1
            if saved % 200 == 0:
                free_space()


if __name__ == "__main__":
    main()
