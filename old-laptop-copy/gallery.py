#!/usr/bin/env python3
"""Small web page for the conveyor camera images. Open http://<pi>:8080

  /            latest image (refreshes itself) + list of days
  /day/<day>   thumbnails of one day, newest first
  /zip/<day>   download a whole day as one .zip
"""
import html
import os
import re
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import cv2

IMAGES = Path(os.environ.get("OUT_DIR", "/var/lib/conveyor-cam/images"))
THUMBS = Path(os.environ.get("THUMB_DIR", "/var/lib/conveyor-cam/thumbs"))
PORT = int(os.environ.get("GALLERY_PORT", "8080"))
PER_PAGE = 120
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FILE = re.compile(r"^[0-9_]+\.jpg$")

CSS = """body{font-family:system-ui,sans-serif;margin:16px;background:#111;color:#eee}
a{color:#7cf}h1{font-size:20px}table td{padding:4px 12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:6px}
.grid a{font-size:12px;color:#aaa;text-decoration:none}.grid img{width:100%;display:block}
.live{max-width:100%;max-height:70vh}.nav{margin:12px 0}"""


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


def thumb(src):
    dst = THUMBS / src.parent.name / src.name
    if not dst.exists():
        img = cv2.imread(str(src))
        if img is None:
            return None
        h, w = img.shape[:2]
        dst.parent.mkdir(parents=True, exist_ok=True)
        small = cv2.resize(img, (320, int(320 * h / w)), interpolation=cv2.INTER_AREA)
        cv2.imwrite(str(dst), small, [cv2.IMWRITE_JPEG_QUALITY, 75])
    return dst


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

    def do_GET(self):
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        try:
            if not parts:
                return self.index()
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

    def index(self):
        last = latest()
        rows = "".join(
            f"<tr><td><a href='/day/{d.name}'>{d.name}</a></td><td>{len(images(d))} images</td>"
            f"<td><a href='/zip/{d.name}'>download .zip</a></td></tr>" for d in days())
        live = (f"<p>Latest: {last.parent.name} {last.stem[:2]}:{last.stem[2:4]}:{last.stem[4:6]}</p>"
                f"<a href='/img/{last.parent.name}/{last.name}'><img class=live src='/latest.jpg?{last.stem}'></a>"
                if last else "<p>No images yet.</p>")
        body = f"<h1>Conveyor camera</h1>{live}<h1>Days</h1><table>{rows}</table>"
        self.send(200, page("Conveyor camera", body, refresh=True).encode())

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
