#!/usr/bin/env python3
"""wardmap: a local, offline WiGLE-style map for wardriver log files.

Each log file you import is treated as one "station" (a spot where you sat and
recorded). Every device heard at 3 or more stations gets an estimated position
plus an uncertainty area. Nothing leaves your machine.

Usage:
    python3 wardmap.py import run1.txt run2.txt ...
    python3 wardmap.py serve              # then open http://127.0.0.1:8765
    python3 wardmap.py estimates > out.csv
"""
import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import sys
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, parse_qs, urlparse

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("WARDMAP_DB", os.path.join(HERE, "wardmap.db"))
M_PER_DEG = 111_320.0  # meters per degree of latitude (close enough here)
MAX_UPLOAD = 50 * 1024 * 1024
# Optional offline basemap: a Protomaps .pmtiles file (see README). Everything
# the map needs is served from this folder, so it works with no internet.
MAP_PATH = os.environ.get("WARDMAP_MAP", os.path.join(HERE, "map.pmtiles"))
VENDOR_DIR = os.path.join(HERE, "vendor")
MAP_LIBS = ("maplibre-gl.mjs", "maplibre-gl-worker.mjs", "maplibre-gl.css", "pmtiles.js", "basemaps.js")
ATTRIBUTION = "© OpenStreetMap contributors"
MIME = {".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".txt": "text/plain; charset=utf-8"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY,
  name TEXT,
  sha TEXT UNIQUE,
  imported_at TEXT DEFAULT CURRENT_TIMESTAMP,
  rows INTEGER,
  lat REAL,
  lon REAL,
  spread_m REAL,
  enabled INTEGER DEFAULT 1,
  dx REAL DEFAULT 0,
  dy REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS obs(
  run_id INTEGER REFERENCES runs(id) ON DELETE CASCADE,
  mac TEXT, ssid TEXT, auth TEXT, first_seen TEXT,
  channel INTEGER, rssi REAL,
  lat REAL, lon REAL, alt REAL, acc REAL,
  type TEXT, band TEXT
);
CREATE INDEX IF NOT EXISTS obs_run ON obs(run_id);
"""

# ---------------------------------------------------------------- parsing

DEFAULT_TAIL = ["AuthMode", "FirstSeen", "Channel", "RSSI", "CurrentLatitude",
                "CurrentLongitude", "AltitudeMeters", "AccuracyMeters", "Type"]


def band_of(typ, channel, freq):
    if typ in ("BLE", "BT"):
        return typ
    if freq:
        if freq < 3000:
            return "2.4"
        return "5" if freq < 5900 else "6"
    return "5" if channel and channel > 14 else "2.4"


def _num(s, default=0.0):
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def parse_log(text):
    """Parse WiGLE-1.4 style CSV text. Returns (rows, skipped).

    SSIDs may contain commas, so everything after the SSID is read from the
    right-hand end of the line, and the SSID is whatever is left in the middle.
    """
    tail = DEFAULT_TAIL
    rows, skipped = [], 0
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("WigleWifi"):
            continue
        if line.startswith("MAC,"):
            cols = [c.strip() for c in line.split(",")]
            if len(cols) > 3:
                tail = cols[2:]
            continue
        parts = line.split(",")
        need = len(tail)
        if len(parts) < need + 2:
            skipped += 1
            continue
        vals = dict(zip(tail, parts[len(parts) - need:]))
        ssid = ",".join(parts[1:len(parts) - need]).strip()
        if len(ssid) >= 2 and ssid[0] == '"' and ssid[-1] == '"':
            ssid = ssid[1:-1].replace('""', '"')
        try:
            lat = float(vals["CurrentLatitude"])
            lon = float(vals["CurrentLongitude"])
            rssi = float(vals["RSSI"])
        except (KeyError, ValueError):
            skipped += 1
            continue
        if abs(lat) < 1e-6 and abs(lon) < 1e-6:
            skipped += 1
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            skipped += 1
            continue
        typ = (vals.get("Type") or "WIFI").strip().upper()
        if typ not in ("WIFI", "BLE", "BT"):
            skipped += 1
            continue
        channel = int(_num(vals.get("Channel")))
        freq = _num(vals.get("Frequency"))
        rows.append({
            "mac": parts[0].strip().upper(), "ssid": ssid,
            "auth": (vals.get("AuthMode") or "").strip(),
            "first_seen": (vals.get("FirstSeen") or "").strip(),
            "channel": channel, "rssi": rssi, "lat": lat, "lon": lon,
            "alt": _num(vals.get("AltitudeMeters")),
            "acc": _num(vals.get("AccuracyMeters")),
            "type": typ, "band": band_of(typ, channel, freq),
        })
    return rows, skipped


# ---------------------------------------------------------------- storage

def connect():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    have = {r["name"] for r in db.execute("PRAGMA table_info(runs)")}
    for col in ("dx", "dy"):  # databases made before map alignment existed
        if col not in have:
            db.execute(f"ALTER TABLE runs ADD COLUMN {col} REAL DEFAULT 0")
    db.commit()
    return db


def import_text(db, name, text):
    sha = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    if db.execute("SELECT 1 FROM runs WHERE sha=?", (sha,)).fetchone():
        return {"name": name, "status": "already imported"}
    rows, skipped = parse_log(text)
    if not rows:
        return {"name": name, "status": "no usable rows", "skipped": skipped}
    lats = np.array([r["lat"] for r in rows])
    lons = np.array([r["lon"] for r in rows])
    clat, clon = float(np.median(lats)), float(np.median(lons))
    kx = M_PER_DEG * math.cos(math.radians(clat))
    dx, dy = (lons - clon) * kx, (lats - clat) * M_PER_DEG
    spread = float(np.sqrt(np.mean(dx ** 2 + dy ** 2)))
    cur = db.execute(
        "INSERT INTO runs(name, sha, rows, lat, lon, spread_m) VALUES (?,?,?,?,?,?)",
        (name, sha, len(rows), clat, clon, spread))
    rid = cur.lastrowid
    db.executemany(
        "INSERT INTO obs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(rid, r["mac"], r["ssid"], r["auth"], r["first_seen"], r["channel"],
          r["rssi"], r["lat"], r["lon"], r["alt"], r["acc"], r["type"], r["band"])
         for r in rows])
    db.commit()
    return {"name": name, "status": "imported", "rows": len(rows),
            "skipped": skipped, "run": rid, "spread_m": round(spread, 1)}


# ------------------------------------------------------------- estimation
# How loud a device is at one meter differs by radio. These offsets (dB,
# relative to 2.4 GHz WiFi) let one set of confidence thresholds serve all.
BAND_OFFSET = {"2.4": 0.0, "5": -6.0, "6": -8.0, "BLE": -20.0, "BT": -20.0}
POWER_EXPONENT = 0.5   # weight = 10 ** (0.5 * rssi / 10): louder pulls harder, gently
GOOD_DBM = -75.0       # adjusted loudest reading at or above this: position is trustworthy
FAIR_DBM = -82.0       # between FAIR and GOOD: rough; below FAIR: direction only
GOOD_RADIUS_M = 8.0
FAIR_RADIUS_M = 45.0   # measured on simulated data: a smaller circle misses too often
MIN_RADIUS_M = 6.0     # about GPS error plus a little


def estimate_device(pts, band, centre, good=GOOD_DBM, fair=FAIR_DBM):
    """pts: (x_m, y_m, rssi) per station (or per sample in path mode).

    Position is a weighted centroid, so it can never land outside the area you
    actually walked: a device beyond your loop comes out pulled back toward it.
    That is why confidence comes from the loudest reading (loud = you were
    close) and why weak devices are reported as a direction, not a spot.
    Returns None if the positions are too bunched up to say anything.
    """
    P = np.array([(p[0], p[1]) for p in pts], float)
    R = np.array([p[2] for p in pts], float)
    if float(np.max(P.max(0) - P.min(0))) < 3.0:
        return None
    if len(R) > 12:  # path mode: use only the loudest quarter of the samples
        keep = np.argsort(R)[-max(6, min(40, len(R) // 4)):]
        P, R = P[keep], R[keep]
    w = 10.0 ** (POWER_EXPONENT * R / 10.0)
    w /= w.sum()
    est = (w[:, None] * P).sum(0)
    adj = float(R.max()) - BAND_OFFSET.get(band, 0.0)
    if adj >= good:
        cls, r = "good", max(MIN_RADIUS_M, GOOD_RADIUS_M)
    elif adj >= fair:
        cls, r = "fair", FAIR_RADIUS_M
    else:
        cls, r = "far", None
    d = est - np.asarray(centre, float)
    return {"x": float(est[0]), "y": float(est[1]), "r": r, "cls": cls,
            "bearing": math.degrees(math.atan2(d[1], d[0]))}


_CRYPTO = {"WEP", "WPA", "WPA2", "WPA3", "RSN", "SAE", "PSK", "EAP", "ENT", "ENTERPRISE",
           "WAPI", "OWE", "CCMP", "TKIP", "GCMP", "EAP192"}
_MODERN = {"WPA2", "WPA3", "RSN", "SAE"}


def classify_auth(auth, typ):
    """Turn the logger's AuthMode text into (readable label, risk).

    risk is "open" (no password), "weak" (WEP, or old WPA with nothing newer),
    or None. Bluetooth entries and empty values give no verdict."""
    if typ != "WIFI" or not auth:
        return "", None
    groups = re.findall(r"\[([^\]]*)\]", auth)
    label = ", ".join(g.replace("_", " ") for g in groups if g) or auth
    tokens = {t for t in re.split(r"[^A-Z0-9]+", auth.upper()) if t}
    if "OPEN" in tokens or not (tokens & _CRYPTO):
        return label, "open"
    if "WEP" in tokens:
        return label, "weak"
    if "WPA" in tokens and not (tokens & _MODERN):
        return label, "weak"
    return label, None


def compute_state(db, mode="station", good=GOOD_DBM, fair=FAIR_DBM):
    runs = db.execute(
        "SELECT id, name, rows, lat, lon, spread_m, enabled, dx, dy FROM runs ORDER BY id"
    ).fetchall()
    enabled = [r for r in runs if r["enabled"]]
    if not runs:
        return {"origin": None, "runs": [], "devices": []}
    ref = enabled or runs
    olat = float(np.mean([r["lat"] for r in ref]))
    olon = float(np.mean([r["lon"] for r in ref]))
    kx = M_PER_DEG * math.cos(math.radians(olat))

    def xy(lat, lon):
        return ((lon - olon) * kx, (lat - olat) * M_PER_DEG)

    # dx, dy are the map-alignment corrections (meters) you pinned; stations and
    # everything estimated from them move together.
    adj = {r["id"]: (r["dx"] or 0.0, r["dy"] or 0.0) for r in runs}
    run_xy = {}
    for r in runs:
        x, y = xy(r["lat"], r["lon"])
        run_xy[r["id"]] = (x + adj[r["id"]][0], y + adj[r["id"]][1])
    out_runs = [{"id": r["id"], "name": r["name"], "rows": r["rows"],
                 "enabled": bool(r["enabled"]), "spread_m": round(r["spread_m"], 1),
                 "x": round(run_xy[r["id"]][0], 2), "y": round(run_xy[r["id"]][1], 2),
                 "adj_m": round(math.hypot(*adj[r["id"]]), 1)}
                for r in runs]
    centre = np.mean([run_xy[r["id"]] for r in ref], axis=0)
    devices = {}
    q = ("SELECT o.run_id, o.mac, o.ssid, o.auth, o.type, o.band, o.rssi, o.lat, o.lon "
         "FROM obs o JOIN runs r ON r.id = o.run_id WHERE r.enabled = 1")
    for row in db.execute(q):
        key = (row["mac"], row["type"])
        d = devices.setdefault(key, {"ssids": Counter(), "auths": Counter(), "band": row["band"],
                                     "per_run": {}, "pts": []})
        if row["auth"]:
            d["auths"][row["auth"]] += 1
        if row["ssid"]:
            d["ssids"][row["ssid"]] += 1
        if mode == "station":
            d["per_run"].setdefault(row["run_id"], []).append(row["rssi"])
        else:
            x, y = xy(row["lat"], row["lon"])
            d["pts"].append((x + adj[row["run_id"]][0], y + adj[row["run_id"]][1], row["rssi"]))
    out = []
    for (mac, typ), d in devices.items():
        if mode == "station":
            for rid, vals in d["per_run"].items():
                x, y = run_xy[rid]
                d["pts"].append((x, y, sum(vals) / len(vals)))
        pts = d["pts"]
        strongest = max(pts, key=lambda p: p[2])
        est = estimate_device(pts, d["band"], centre, good, fair) if len(pts) >= 3 else None
        auth_raw = d["auths"].most_common(1)[0][0] if d["auths"] else ""
        auth_label, risk = classify_auth(auth_raw, typ)
        item = {"mac": mac, "ssid": d["ssids"].most_common(1)[0][0] if d["ssids"] else "",
                "type": typ, "band": d["band"], "k": len(pts),
                "peak": round(max(p[2] for p in pts), 1),
                "auth": auth_label, "risk": risk}
        if est:
            item.update({"x": round(est["x"], 2), "y": round(est["y"], 2),
                         "r": est["r"], "cls": est["cls"],
                         "bearing": round(est["bearing"], 1)})
        else:
            item.update({"x": round(strongest[0], 2), "y": round(strongest[1], 2),
                         "r": None, "cls": "seen", "bearing": None})
        item["lat"] = round(olat + item["y"] / M_PER_DEG, 7)
        item["lon"] = round(olon + item["x"] / kx, 7)
        out.append(item)
    order = {"good": 0, "fair": 1, "far": 2, "seen": 3}
    out.sort(key=lambda i: (order[i["cls"]], -i["peak"]))
    return {"origin": {"lat": olat, "lon": olon}, "runs": out_runs, "devices": out,
            "settings": {"mode": mode, "good": good, "fair": fair}}


_cache = {}


def cached_state(db, mode, good, fair):
    sig = tuple((r["id"], r["enabled"], r["dx"], r["dy"]) for r in db.execute("SELECT id, enabled, dx, dy FROM runs"))
    key = (sig, mode, good, fair)
    if key not in _cache:
        if len(_cache) > 4:
            _cache.clear()
        _cache[key] = compute_state(db, mode, good, fair)
    return _cache[key]


def estimates_csv(state):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["MAC", "SSID", "Type", "Band", "Samples", "PeakRSSI", "Lat", "Lon",
                "RadiusM", "Class", "BearingDeg", "Security", "SecurityRisk"])
    for d in state["devices"]:
        w.writerow([d["mac"], d["ssid"], d["type"], d["band"], d["k"], d["peak"],
                    d["lat"], d["lon"], d["r"] if d["r"] is not None else "",
                    d["cls"], d["bearing"] if d["bearing"] is not None else "",
                    d["auth"], d["risk"] or ""])
    return buf.getvalue()


# ----------------------------------------------------------------- server

LOCK = threading.Lock()


def _settings(qs):
    mode = qs.get("mode", ["station"])[0]
    mode = mode if mode in ("station", "path") else "station"
    good = min(max(_num(qs.get("good", [str(GOOD_DBM)])[0], GOOD_DBM), -100.0), -40.0)
    fair = min(max(_num(qs.get("fair", [str(FAIR_DBM)])[0], FAIR_DBM), -110.0), good)
    return mode, good, fair


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json", cache="no-store"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _send_map(self):
        """Serve the .pmtiles file, honoring HTTP Range requests (the map
        reader only fetches the pieces it needs, not the whole file)."""
        try:
            size = os.path.getsize(MAP_PATH)
        except OSError:
            return self._send(404, {"error": "no map file"})
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if not m or not (m.group(1) or m.group(2)):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if m.group(1) == "":  # suffix form: the last N bytes
                start = max(size - int(m.group(2)), 0)
            else:
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            with open(MAP_PATH, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except OSError:
            pass  # the browser closed the connection early; nothing to do

    def _local_only(self):
        """Refuse requests that did not come from a page on this computer.

        Stops a random website open in your browser from talking to the
        server (including DNS rebinding tricks)."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):
            return False
        origin = self.headers.get("Origin")
        return not origin or urlparse(origin).hostname in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._local_only():
            return self._send(403, {"error": "forbidden"})
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if u.path == "/api/map-info":
            have = os.path.isfile(MAP_PATH)
            libs = all(os.path.isfile(os.path.join(VENDOR_DIR, f)) for f in MAP_LIBS)
            return self._send(200, {"pmtiles": have, "libs": libs, "attribution": ATTRIBUTION,
                                    "bytes": os.path.getsize(MAP_PATH) if have else 0})
        if u.path == "/map.pmtiles":
            return self._send_map()
        if u.path.startswith("/fonts/"):
            # Map label glyphs. A range we did not ship gets an empty (valid) file:
            # those characters just draw blank, with no error.
            m = re.fullmatch(r"/fonts/([A-Za-z0-9 _,-]+)/(\d+-\d+)\.pbf", unquote(u.path))
            if not m:
                return self._send(404, {"error": "not found"})
            stack = m.group(1).split(",")[0].strip()
            path = os.path.join(VENDOR_DIR, "fonts", stack, m.group(2) + ".pbf")
            body = b""
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    body = f.read()
            return self._send(200, body, "application/x-protobuf", cache="max-age=3600")
        if u.path.startswith("/vendor/"):
            name = u.path[len("/vendor/"):]
            path = os.path.join(VENDOR_DIR, name)
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) or not os.path.isfile(path):
                return self._send(404, {"error": "not found"})
            with open(path, "rb") as f:
                body = f.read()
            ctype = MIME.get(os.path.splitext(name)[1].lower(), "application/octet-stream")
            return self._send(200, body, ctype, cache="max-age=3600")
        if u.path in ("/api/state", "/api/estimates.csv"):
            mode, good, fair = _settings(qs)
            with LOCK:
                db = connect()
                state = cached_state(db, mode, good, fair)
                db.close()
            if u.path == "/api/state":
                return self._send(200, state)
            return self._send(200, estimates_csv(state), "text/csv; charset=utf-8")
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._local_only():
            return self._send(403, {"error": "forbidden"})
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            return self._send(413, {"error": "file too large"})
        body = self.rfile.read(length) if length else b""
        with LOCK:
            db = connect()
            try:
                if u.path == "/api/upload":
                    name = os.path.basename(qs.get("name", ["upload.txt"])[0])
                    res = import_text(db, name, body.decode("utf-8", "replace"))
                    return self._send(200, res)
                parts = u.path.strip("/").split("/")
                if parts == ["api", "adjust", "reset"]:
                    db.execute("UPDATE runs SET dx = 0, dy = 0")
                    db.commit()
                    return self._send(200, {"ok": True})
                if len(parts) == 4 and parts[:2] == ["api", "run"] and parts[2].isdigit():
                    rid = int(parts[2])
                    if parts[3] == "toggle":
                        db.execute("UPDATE runs SET enabled = 1 - enabled WHERE id=?", (rid,))
                    elif parts[3] == "delete":
                        db.execute("DELETE FROM runs WHERE id=?", (rid,))
                    elif parts[3] == "adjust":
                        # Add a correction (meters, east/north) to one station or to all of them.
                        ddx = min(max(_num(qs.get("dx", ["0"])[0]), -5000.0), 5000.0)
                        ddy = min(max(_num(qs.get("dy", ["0"])[0]), -5000.0), 5000.0)
                        if qs.get("all", ["0"])[0] == "1":
                            db.execute("UPDATE runs SET dx = dx + ?, dy = dy + ?", (ddx, ddy))
                        else:
                            db.execute("UPDATE runs SET dx = dx + ?, dy = dy + ? WHERE id=?", (ddx, ddy, rid))
                    else:
                        return self._send(404, {"error": "not found"})
                    db.commit()
                    return self._send(200, {"ok": True})
                self._send(404, {"error": "not found"})
            finally:
                db.close()


def serve(port):
    # Bound to localhost only, so nothing else on your network can reach it.
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"wardmap running at http://127.0.0.1:{port}  (Ctrl+C to stop)")
    print(f"database: {DB_PATH}")
    if os.path.isfile(MAP_PATH):
        print(f"offline map: {MAP_PATH}")
    else:
        print("offline map: none (grid only). See README to add a map.pmtiles file.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


def main():
    global DB_PATH, MAP_PATH
    ap = argparse.ArgumentParser(description="Local wardriving map")
    ap.add_argument("--db", help="database file (default: wardmap.db next to this script)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_imp = sub.add_parser("import", help="import log files")
    p_imp.add_argument("files", nargs="+")
    p_srv = sub.add_parser("serve", help="start the map page")
    p_srv.add_argument("--port", type=int, default=8765)
    p_srv.add_argument("--map", help="path to a Protomaps .pmtiles file (default: map.pmtiles next to this script)")
    p_est = sub.add_parser("estimates", help="print estimated positions as CSV")
    p_est.add_argument("--good", type=float, default=GOOD_DBM)
    p_est.add_argument("--fair", type=float, default=FAIR_DBM)
    p_est.add_argument("--mode", choices=["station", "path"], default="station")
    args = ap.parse_args()
    if args.db:
        DB_PATH = args.db
    if args.cmd == "import":
        db = connect()
        for path in args.files:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                print(import_text(db, os.path.basename(path), f.read()))
        db.close()
    elif args.cmd == "serve":
        if args.map:
            MAP_PATH = args.map
        serve(args.port)
    elif args.cmd == "estimates":
        db = connect()
        sys.stdout.write(estimates_csv(compute_state(db, args.mode, args.good, args.fair)))


if __name__ == "__main__":
    main()
