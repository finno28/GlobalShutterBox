#!/usr/bin/env python3
"""Small web page for the conveyor camera images. Open http://<pi>:8080

  /            live view (2 fps, belt moving or not) + list of days
  /day/<day>   thumbnails of one day, newest first
  /zip/<day>   download a whole day as one .zip
  /tests       exposure test runs (made by exposure_test.py)
  /camera      choose exposure, gain, brightness, gamma, shadow boost (capture.py applies them)
"""
import html
import json
import os
import re
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import cv2

IMAGES = Path(os.environ.get("OUT_DIR", "/var/lib/conveyor-cam/images"))
THUMBS = Path(os.environ.get("THUMB_DIR", "/var/lib/conveyor-cam/thumbs"))
TESTS = Path(os.environ.get("TEST_DIR", "/var/lib/conveyor-cam/tests"))
SETTINGS = Path(os.environ.get("SETTINGS_FILE", "/var/lib/conveyor-cam/config/camera.json"))
LIVE = Path(os.environ.get("LIVE_DIR", "/dev/shm/conveyor-cam"))
PORT = int(os.environ.get("GALLERY_PORT", "8080"))
# Exposure in UVC units of 0.1 ms (camera allows 1-10000); gain 0-190
EXPOSURES = [1, 2, 5, 10, 20, 30, 40, 50, 60, 80, 100, 150] + list(range(200, 401, 20)) + [500, 1000]
GAINS = sorted(set(range(0, 191, 10)) | {128, 185})
LEVELS = sorted(set(range(0, 256, 16)) | {128, 255})  # brightness and gamma, 0-255
BOOSTS = ["off", "low", "medium", "high"]
DEFAULTS = {"exposure": "auto", "gain": 128, "brightness": 128, "gamma": 128, "boost": "off"}
PER_PAGE = 120
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FILE = re.compile(r"^[0-9_]+\.jpg$")
RUN = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}$")
SHOT = re.compile(r"^(auto|e(\d{5}))_g(\d+)_(\d+)\.jpg$")

CSS = """body{font-family:system-ui,sans-serif;margin:16px;background:#111;color:#eee}
a{color:#7cf}h1{font-size:20px}table td{padding:4px 12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:6px}
.grid a{font-size:12px;color:#aaa;text-decoration:none}.grid img{width:100%;display:block}
h2{font-size:15px;margin:18px 0 6px}.live{max-width:100%;max-height:70vh}.nav{margin:12px 0}
form.cam{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin:12px 0}
select,button{font-size:16px;padding:6px 8px}.ok{color:#8d8}
form.use{display:inline;margin-left:10px}form.use button{font-size:12px;padding:2px 8px}"""


def ms(e):
    return "auto" if e == "auto" else f"{int(e) / 10:g} ms"


def camera_settings():
    """What the web page last chose; before that, EXPOSURE from the config file."""
    s = dict(DEFAULTS)
    try:
        s.update(json.loads(SETTINGS.read_text()))
    except (OSError, ValueError, TypeError):
        env = os.environ.get("EXPOSURE", "").strip()
        if env:
            s["exposure"] = int(float(env))
    return s


def save_camera_settings(s):
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS.with_suffix(".tmp")
    tmp.write_text(json.dumps(s))
    tmp.replace(SETTINGS)  # capture.py never sees a half-written file


def days():
    if not IMAGES.exists():
        return []
    return sorted((d for d in IMAGES.iterdir() if d.is_dir() and DAY.match(d.name)), reverse=True)


def images(day):
    return sorted(day.glob("*.jpg"), reverse=True)


def latest():
    for d in days():
        imgs = images(d)
        if imgs:
            return imgs[0]
    return None


def runs():
    if not TESTS.exists():
        return []
    return sorted((d for d in TESTS.iterdir() if d.is_dir() and RUN.match(d.name)), reverse=True)


def shot_label(name):
    m = SHOT.match(name)
    if not m:
        return name
    exp = "auto exposure" if m[1] == "auto" else f"{int(m[2]) / 10:g} ms"
    return f"{exp}, gain {m[3]}"


def thumb(src, sub=""):
    dst = THUMBS / sub / src.parent.name / src.name
    if not dst.exists():
        img = cv2.imread(str(src))
        if img is None:
            return None
        h, w = img.shape[:2]
        dst.parent.mkdir(parents=True, exist_ok=True)
        small = cv2.resize(img, (320, int(320 * h / w)), interpolation=cv2.INTER_AREA)
        ok, jpg = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 75])
        if not ok:
            return None
        tmp = dst.with_suffix(".part")  # renamed into place: a power cut never leaves half a thumbnail
        tmp.write_bytes(jpg.tobytes())
        tmp.replace(dst)
    return dst


# Live view: fetch the next frame as soon as the last one has loaded, at most every
# 400 ms, and show whether the belt is moving and whether the camera is running.
LIVE_HTML = """<p id=status>Connecting...</p><a href='/live.jpg' target=_blank><img class=live id=live></a>
<script>
const img = document.getElementById('live'), st = document.getElementById('status');
function next() { setTimeout(() => { img.src = '/live.jpg?' + Date.now(); }, 400); }
img.onload = next; img.onerror = () => setTimeout(next, 1600);
next();
setInterval(async () => {
  try {
    const s = await (await fetch('/status.json?' + Date.now())).json();
    const age = Date.now() / 1000 - s.time;
    st.textContent = age > 5 ? 'Camera not running (last frame ' + Math.round(age) + ' s ago)'
      : (s.moving ? 'Belt MOVING, saving images' : 'Belt stopped, not saving') + ' (motion ' + s.score + ')'
      + ('light' in s ? (s.light ? ', lamp ON' : ', lamp off') : '')
      + ('sharpness' in s ? ' | sharpness ' + s.sharpness + ' (focus: turn the lens for the highest number)' : '');
  } catch (e) { st.textContent = 'No live view yet'; }
}, 1000);
</script>"""


def page(title, body, refresh=False):
    meta = '<meta http-equiv="refresh" content="5">' if refresh else ""
    return (f"<!DOCTYPE html><html><head><meta charset=utf-8><meta name=viewport "
            f'content="width=device-width,initial-scale=1">{meta}<title>{html.escape(title)}'
            f"</title><style>{CSS}</style></head><body>{body}</body></html>")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, data, ctype="text/html; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def file(self, path):
        if not path or not path.is_file():
            return self.send(404, b"not found", "text/plain")
        self.send(200, path.read_bytes(), "image/jpeg", {"Cache-Control": "max-age=86400"})

    def live(self, name, ctype):
        try:
            data = (LIVE / name).read_bytes()
        except OSError:
            return self.send(404, b"not found", "text/plain")
        self.send(200, data, ctype, {"Cache-Control": "no-store"})

    def do_GET(self):
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        try:
            if not parts:
                return self.index()
            if parts == ["live.jpg"]:
                return self.live("live.jpg", "image/jpeg")
            if parts == ["status.json"]:
                return self.live("status.json", "application/json")
            if parts == ["tests"]:
                return self.tests()
            if parts == ["camera"]:
                return self.camera("saved" in url.query)
            if len(parts) >= 2 and parts[0] in ("tests", "test-img", "test-thumb") and RUN.match(parts[1]):
                run = TESTS / parts[1]
                if parts[0] == "tests" and len(parts) == 2:
                    return self.test_run(run)
                if len(parts) == 3 and SHOT.match(parts[2]):
                    src = run / parts[2]
                    if parts[0] == "test-img":
                        return self.file(src)
                    return self.file(thumb(src, "tests") if src.exists() else None)
            if parts[0] == "latest.jpg":
                return self.file(latest())
            if len(parts) >= 2 and DAY.match(parts[1]):
                day = IMAGES / parts[1]
                if parts[0] == "day" and len(parts) == 2:
                    page_no = int(parse_qs(url.query).get("page", ["0"])[0])
                    return self.day(day, page_no)
                if parts[0] == "zip" and len(parts) == 2:
                    return self.zip(day)
                if parts[0] in ("img", "thumb") and len(parts) == 3 and FILE.match(parts[2]):
                    src = day / parts[2]
                    return self.file(src if parts[0] == "img" else (thumb(src) if src.exists() else None))
            self.send(404, b"not found", "text/plain")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        if urlparse(self.path).path != "/camera":
            return self.send(404, b"not found", "text/plain")
        n = int(self.headers.get("Content-Length") or 0)
        form = parse_qs(self.rfile.read(min(n, 1000)).decode(errors="replace"))
        s = camera_settings()  # fields not in the form stay as they are
        limits = {"gain": (0, 190), "brightness": (0, 255), "gamma": (0, 255)}
        try:
            if "exposure" in form:
                e = form["exposure"][0]
                s["exposure"] = "auto" if e == "auto" else int(e)
                if s["exposure"] != "auto" and not 1 <= s["exposure"] <= 10000:
                    raise ValueError
            for k, (lo, hi) in limits.items():
                if k in form:
                    s[k] = int(form[k][0])
                    if not lo <= s[k] <= hi:
                        raise ValueError
            if "boost" in form:
                s["boost"] = form["boost"][0]
                if s["boost"] not in BOOSTS:
                    raise ValueError
        except ValueError:
            return self.send(400, b"bad setting", "text/plain")
        save_camera_settings(s)
        back = form.get("back", ["/camera?saved"])[0]
        if not back.startswith("/") or back.startswith("//"):
            back = "/camera?saved"
        self.send(303, b"", "text/plain", {"Location": back})

    def camera(self, saved):
        s = camera_settings()
        exp = s["exposure"]
        opt = lambda v, cur, label: f"<option value='{v}'{' selected' if v == cur else ''}>{label}</option>"

        def select(name, values, label=str):
            values = sorted(set(values) | {s[name]})
            mark = lambda v: label(v) + (" (default)" if v == DEFAULTS[name] else "")
            return f"<select name={name}>" + "".join(opt(v, s[name], mark(v)) for v in values) + "</select>"
        exp_opts = "".join(opt(e, exp, "Auto" if e == "auto" else ms(e))
                           for e in ["auto"] + sorted(set(EXPOSURES) | ({exp} - {"auto"})))
        boost_opts = "".join(opt(b, s["boost"], b.capitalize()) for b in BOOSTS)
        note = "<span class=ok>Saved. The camera switches within a second or two.</span>" if saved else ""
        body = (f"<h1><a href='/'>Conveyor camera</a> / Camera settings</h1>"
                f"<form class=cam method=post action=/camera>"
                f"<label>Exposure time <select name=exposure>{exp_opts}</select></label>"
                f"<label>Gain {select('gain', GAINS)}</label>"
                f"<label>Brightness {select('brightness', LEVELS)}</label>"
                f"<label>Gamma {select('gamma', LEVELS)}</label>"
                f"<label>Shadow boost <select name=boost>{boost_opts}</select></label>"
                f"<button>Apply</button>{note}</form>"
                f"<p>Now: exposure {ms(exp)}, gain {s['gain']}, brightness {s['brightness']}, "
                f"gamma {s['gamma']}, shadow boost {s['boost']}.</p>"
                f"<p>Shorter exposure = less motion blur but darker; more gain = brighter but grainier. "
                f"Brightness and gamma are done in the camera before the JPEG is made; gamma lifts "
                f"dark and middle tones more than bright ones (try both directions, cameras differ). "
                f"Shadow boost is done on the Pi before saving and brightens dark areas without "
                f"blowing out bright ones. Focus is set by turning the lens by hand: hold "
                f"something with print at belt distance and turn slowly until the sharpness "
                f"number in the live view is highest. Compare exposure and gain under "
                f"<a href='/tests'>Exposure tests</a>.</p>"
                f"<h2>Live view</h2>{LIVE_HTML}")
        self.send(200, page("Camera settings", body).encode())

    def index(self):
        last, cs = latest(), camera_settings()
        rows = "".join(
            f"<tr><td><a href='/day/{d.name}'>{d.name}</a></td><td>{len(images(d))} images</td>"
            f"<td><a href='/zip/{d.name}'>download .zip</a></td></tr>" for d in days())
        saved = (f"Last saved image: <a href='/img/{last.parent.name}/{last.name}'>{last.parent.name} "
                 f"{last.stem[:2]}:{last.stem[2:4]}:{last.stem[4:6]}</a>" if last else "No saved images yet")
        live = LIVE_HTML + f"<p>{saved}</p>"
        body = (f"<h1>Conveyor camera</h1>{live}<p><a href='/camera'>Camera settings</a> (exposure {ms(cs['exposure'])}, "
                f"gain {cs['gain']}) &middot; <a href='/tests'>Exposure tests</a></p>"
                f"<h1>Days</h1><table>{rows}</table>")
        self.send(200, page("Conveyor camera", body).encode())

    def day(self, day, page_no):
        imgs = images(day) if day.is_dir() else []
        chunk = imgs[page_no * PER_PAGE:(page_no + 1) * PER_PAGE]
        cells = "".join(
            f"<a href='/img/{day.name}/{f.name}' target=_blank><img loading=lazy "
            f"src='/thumb/{day.name}/{f.name}'>{f.stem[:2]}:{f.stem[2:4]}:{f.stem[4:6]}.{f.stem[7:]}</a>"
            for f in chunk)
        nav = []
        if page_no > 0:
            nav.append(f"<a href='?page={page_no - 1}'>&larr; newer</a>")
        if (page_no + 1) * PER_PAGE < len(imgs):
            nav.append(f"<a href='?page={page_no + 1}'>older &rarr;</a>")
        nav = "<div class=nav>" + " &nbsp; ".join(nav) + "</div>"
        body = (f"<h1><a href='/'>Conveyor camera</a> / {day.name}</h1>"
                f"<p>{len(imgs)} images &middot; <a href='/zip/{day.name}'>download all as .zip</a></p>"
                f"{nav}<div class=grid>{cells}</div>{nav}")
        self.send(200, page(day.name, body).encode())

    def tests(self):
        rows = "".join(
            f"<tr><td><a href='/tests/{r.name}'>{r.name[:10]} {r.name[11:13]}:{r.name[13:15]}</a></td>"
            f"<td>{len(list(r.glob('*.jpg')))} images</td></tr>" for r in runs())
        body = (f"<h1><a href='/'>Conveyor camera</a> / Exposure tests</h1>"
                f"<p>Shorter exposure = less motion blur but a darker image. Each row is one "
                f"setting, shot several times so some frames catch the belt moving.</p>"
                f"<table>{rows or '<tr><td>No test runs yet.</td></tr>'}</table>")
        self.send(200, page("Exposure tests", body).encode())

    def test_run(self, run):
        if not run.is_dir():
            return self.send(404, b"not found", "text/plain")
        groups = {}
        for f in sorted(run.glob("*.jpg")):
            m = SHOT.match(f.name)
            if m:  # group by setting, sorted gain then exposure, auto first
                key = (int(m[3]), -1 if m[1] == "auto" else int(m[2]))
                groups.setdefault(key, []).append(f)
        def use(key):
            gain, exp = key
            return (f"<form class=use method=post action=/camera><input type=hidden name=exposure "
                    f"value={'auto' if exp < 0 else exp}><input type=hidden name=gain value={gain}>"
                    f"<input type=hidden name=back value='/camera?saved'><button>Use these settings</button></form>")
        sections = "".join(
            f"<h2>{html.escape(shot_label(fs[0].name))}{use(k)}</h2><div class=grid>" + "".join(
                f"<a href='/test-img/{run.name}/{f.name}' target=_blank><img loading=lazy "
                f"src='/test-thumb/{run.name}/{f.name}'>shot {f.stem.rsplit('_', 1)[1]}</a>" for f in fs)
            + "</div>" for k, fs in sorted(groups.items()))
        body = f"<h1><a href='/'>Conveyor camera</a> / <a href='/tests'>Exposure tests</a> / {run.name}</h1>{sections}"
        self.send(200, page(f"Test {run.name}", body).encode())

    def zip(self, day):
        if not day.is_dir():
            return self.send(404, b"not found", "text/plain")
        # Stream the zip (no size known in advance); the connection closes at the end
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f'attachment; filename="conveyor-{day.name}.zip"')
        self.end_headers()
        with zipfile.ZipFile(self.wfile, "w", zipfile.ZIP_STORED) as z:
            for f in sorted(day.glob("*.jpg")):
                z.write(f, f"{day.name}/{f.name}")


if __name__ == "__main__":
    print(f"gallery on port {PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
