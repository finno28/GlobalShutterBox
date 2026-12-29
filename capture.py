#!/usr/bin/env python3
"""Conveyor belt camera: saves 2 JPEGs/second while the belt is moving.

Also switches a lamp over the belt through a relay: on as soon as the belt
moves, off after LIGHT_OFF_AFTER seconds without movement.

Belt movement is detected by comparing consecutive frames. Settings come from
environment variables (see /etc/default/conveyor-cam). Run with --debug to
print the motion score of every frame, to tune MOTION_THRESHOLD.
"""
import glob
import json
import logging
import os
import shutil
import signal
import subprocess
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
# Exposure, gain, brightness, gamma and shadow boost chosen on the web page;
# overrides EXPOSURE when present
SETTINGS = Path(E("SETTINGS_FILE", "/var/lib/conveyor-cam/config/camera.json"))
# Live view for the web page: every frame, belt moving or not. In RAM (/dev/shm)
# so 2 writes a second do not wear out the SD card.
LIVE_DIR = Path(E("LIVE_DIR", "/dev/shm/conveyor-cam"))
# Lamp relay (BCM GPIO number). RELAY_PIN empty = no lamp.
RELAY_PIN = E("RELAY_PIN", "17")
RELAY_ACTIVE_HIGH = E("RELAY_ACTIVE_HIGH", "1") == "1"  # 0 for a low-level-trigger relay
LIGHT_OFF_AFTER = float(E("LIGHT_OFF_AFTER", "30"))     # seconds of no movement; 300 in production
# Switching the lamp changes the whole picture (and auto exposure re-adjusts):
# ignore motion for this long afterwards, or the lamp would keep itself on
LIGHT_SETTLE = float(E("LIGHT_SETTLE", "3"))
CAMERA_FPS = float(E("CAMERA_FPS", "10"))  # what the camera streams; FPS of those are kept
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
                # We keep only FPS frames a second; less data over USB than the default 30
                cap.set(cv2.CAP_PROP_FPS, CAMERA_FPS)
                # Hand us the camera's JPEG bytes undecoded, so damaged frames can be spotted
                cap.set(cv2.CAP_PROP_CONVERT_RGB, 0)
                if EXPOSURE:
                    cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)  # 1 = manual on V4L2
                    cap.set(cv2.CAP_PROP_EXPOSURE, float(EXPOSURE))
                w, h = cap.get(cv2.CAP_PROP_FRAME_WIDTH), cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
                log(f"camera {dev} open at {w:.0f}x{h:.0f}")
                return cap, dev
        log("waiting for camera...")
        time.sleep(3)


def settings_mtime():
    try:
        return SETTINGS.stat().st_mtime
    except OSError:
        return None


# Shadow boost: CLAHE (local contrast) on the saved images only, not motion detection
BOOST_CLIP = {"off": 0, "low": 1.5, "medium": 2.5, "high": 4.0}
_clahe = None


def apply_settings(dev):
    """Set camera controls and shadow boost from the web page's settings file."""
    global _clahe
    try:
        s = json.loads(SETTINGS.read_text())
        exposure, gain = s.get("exposure", "auto"), int(s.get("gain", 128))
        brightness, gamma = int(s.get("brightness", 128)), int(s.get("gamma", 128))
        boost = s.get("boost", "off")
    except (OSError, ValueError, TypeError) as e:
        log(f"cannot read {SETTINGS}: {e}")
        return
    # One control per call and in this order: the camera rejects a whole batch when
    # it holds a control that is not active yet
    ctls = [f"gain={gain}", f"brightness={brightness}", f"gamma={gamma}"]
    if exposure == "auto":
        ctls.append("auto_exposure=3")
    else:
        ctls += ["auto_exposure=1", f"exposure_time_absolute={int(exposure)}"]
    for c in ctls:
        r = subprocess.run(["v4l2-ctl", "-d", dev, "-c", c], capture_output=True, text=True)
        if r.returncode:
            log(f"v4l2-ctl {c} failed: {r.stderr.strip()}")
    clip = BOOST_CLIP.get(boost, 0)
    _clahe = cv2.createCLAHE(clipLimit=clip, tileGridSize=(8, 8)) if clip else None
    exp = "auto" if exposure == "auto" else f"{int(exposure) / 10:g} ms"
    log(f"camera settings: exposure {exp}, gain {gain}, brightness {brightness}, "
        f"gamma {gamma}, shadow boost {boost}")


def shadow_boost(frame):
    """Brighten dark areas without blowing out bright ones (on lightness only)."""
    if _clahe is None:
        return frame
    lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
    lab[:, :, 0] = _clahe.apply(lab[:, :, 0])
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def jpeg_ok(b):
    """False for a damaged MJPEG frame (data lost over USB): such frames decode with a
    grey bar. Checks start/end markers and that the restart markers run 0-7 in order."""
    if not (b.startswith(b"\xff\xd8") and b.rstrip(b"\x00").endswith(b"\xff\xd9")):
        return False
    n, i = 0, b.find(b"\xff", b.find(b"\xff\xda") + 2)
    while 0 <= i < len(b) - 1:
        m = b[i + 1]
        if 0xD0 <= m <= 0xD7:
            if m - 0xD0 != n % 8:
                return False
            n += 1
        i = b.find(b"\xff", i + 2)
    return True


def decode(raw):
    """Decoded frame, or None if the camera's JPEG was damaged."""
    if raw.ndim == 3:  # driver already decoded it (CONVERT_RGB not supported): no check possible
        return raw
    b = raw.tobytes()
    return cv2.imdecode(raw.reshape(-1), cv2.IMREAD_COLOR) if jpeg_ok(b) else None


def small_gray(frame):
    g = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    g = cv2.resize(g, (160, 100), interpolation=cv2.INTER_AREA)
    return cv2.GaussianBlur(g, (5, 5), 0)


def sharpness(frame):
    """Focus measure for turning the lens: detail in the centre of the picture."""
    h, w = frame.shape[:2]
    c = frame[h // 4:3 * h // 4, w // 4:3 * w // 4]
    c = c if c.ndim == 2 else cv2.cvtColor(c, cv2.COLOR_BGR2GRAY)
    return float(cv2.Laplacian(c, cv2.CV_64F).var())


def write_live(frame, moving, score, light):
    """Latest frame + belt status for the web page; renamed into place so it is never half-written."""
    try:
        LIVE_DIR.mkdir(parents=True, exist_ok=True)
        ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if ok:
            tmp = LIVE_DIR / "live.jpg.tmp"
            tmp.write_bytes(jpg.tobytes())
            tmp.replace(LIVE_DIR / "live.jpg")
        tmp = LIVE_DIR / "status.json.tmp"
        tmp.write_text(json.dumps({"moving": moving, "score": round(score, 1), "light": light,
                                  "sharpness": round(sharpness(frame), 1), "time": time.time()}))
        tmp.replace(LIVE_DIR / "status.json")
    except OSError as e:
        log(f"cannot write live view: {e}")


class Lamp:
    """Relay-switched lamp; does nothing if the GPIO cannot be opened."""

    def __init__(self):
        self.dev, self.on = None, False
        if not RELAY_PIN:
            return
        try:
            from gpiozero import OutputDevice
            self.dev = OutputDevice(int(RELAY_PIN), active_high=RELAY_ACTIVE_HIGH,
                                    initial_value=False)
            log(f"lamp relay on GPIO{RELAY_PIN}, off after {LIGHT_OFF_AFTER:g} s without movement")
        except Exception as e:  # no gpiozero / not a Pi / no permission: keep the camera running
            log(f"lamp relay disabled: {e}")

    def set(self, on):
        if on == self.on:
            return False
        self.on = on
        if self.dev:
            self.dev.value = on
        log(f"lamp {'ON' if on else 'OFF'}")
        return True


def save_jpeg(path, frame):
    """Write under a temporary name, then rename: a power cut mid-write leaves a stray
    .part file (deleted at the next start) instead of a broken .jpg among the images."""
    ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    if not ok:
        return
    tmp = path.with_suffix(".part")
    try:
        tmp.write_bytes(jpg.tobytes())
        tmp.replace(path)
    except OSError as e:
        log(f"cannot save {path.name}: {e}")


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
    for f in OUT_DIR.glob("*/*.part"):  # left by a power cut mid-write
        f.unlink(missing_ok=True)
    cap, dev = open_camera()
    applied, next_check = None, 0.0
    prev, moving, run = None, False, 0
    period, next_t, saved, damaged = 1.0 / FPS, time.monotonic(), 0, 0
    lamp = Lamp()
    # lamp starts on for LIGHT_OFF_AFTER seconds: a visible check that the relay works
    last_moving, settle_until = time.monotonic(), 0.0
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # so systemctl stop runs the finally
    try:
        while True:
            # Keep grabbing so the frame we keep is fresh, not stale from the buffer
            if not cap.grab():
                log("camera lost, reconnecting")
                cap.release()
                cap, dev = open_camera()
                prev, applied = None, None
                continue
            now = time.monotonic()
            if now >= next_check:  # pick up changes made on the web page
                next_check = now + 1
                mtime = settings_mtime()
                if mtime is not None and mtime != applied:
                    apply_settings(dev)
                    applied, prev = mtime, None  # brightness jump is not belt motion
            if now < next_t:
                continue
            ok, raw = cap.retrieve()
            frame = decode(raw) if ok else None
            if frame is None:  # damaged: take the next frame instead (next_t not advanced)
                damaged += 1
                if damaged % 100 == 0:
                    log(f"{damaged} damaged camera frames skipped so far (USB transfer errors)")
                continue
            next_t = max(next_t + period, now)

            g = small_gray(frame)
            score = float(cv2.absdiff(g, prev).mean()) if prev is not None else 0.0
            prev = g
            is_motion = score > MOTION_THRESHOLD
            if now < settle_until:  # lamp just switched: the change in light is not motion
                is_motion, run, prev = moving, 0, None

            # hysteresis: avoid flicker between running/stopped
            run = run + 1 if is_motion != moving else 0
            if run >= (START_FRAMES if not moving else STOP_FRAMES):
                moving, run = not moving, 0
                log(f"belt {'RUNNING' if moving else 'STOPPED'} (score {score:.1f})")
            if moving:
                last_moving = now
            if lamp.set(moving or now - last_moving < LIGHT_OFF_AFTER):
                settle_until, prev = now + LIGHT_SETTLE, None
            if DEBUG:
                print(f"score {score:6.2f} {'REC' if moving else '-'} "
                      f"{'LAMP' if lamp.on else ''}", flush=True)

            out = shadow_boost(frame)  # what a saved image looks like with the current settings
            write_live(out, moving, score, lamp.on)
            if moving:
                ts = datetime.now()
                day = OUT_DIR / ts.strftime("%Y-%m-%d")
                day.mkdir(exist_ok=True)
                save_jpeg(day / (ts.strftime("%H%M%S_%f")[:-3] + ".jpg"), out)
                saved += 1
                if saved % 200 == 0:
                    free_space()
    finally:
        lamp.set(False)


if __name__ == "__main__":
    main()
