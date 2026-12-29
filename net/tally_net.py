#!/usr/bin/env python3
"""TALLY 1090 network view helper, for TALLY STATION.

Asks adsb.fi (a network this station feeds) for its aircraft list and hands each TALLY 1090
screen only the planes inside the map it is looking at.

- Asks adsb.fi only while a screen has the N button on, and at most once every 31 seconds.
- Keeps the list in memory only. Writes no file, and never talks to readsb, tar1090, lighttpd or
  any feeder. The only station data it hands out is tally_memory.py's two files, to the TALLY DECK.
- Answers private and Tailscale addresses only. Takes nothing in but a map box.
- Standard library only. adsb.fi's data is for personal, non-commercial use and must be credited;
  the map does that.
"""
import gzip, io, ipaddress, json, math, os, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("TALLY_NET_PORT", "8789"))
SOURCE = os.environ.get("TALLY_NET_SOURCE", "https://opendata.adsb.fi/api/v2/snapshot")
MEMORY = os.environ.get("TALLY_OUT", "/run/tally-memory")
GAP = 31.0        # seconds between two questions to adsb.fi (their limit is one every 30)
STALE = 120.0     # a list older than this is not shown
IDLE = 300.0      # nobody asked for this long: let the list go
MOST = 4000       # never more planes than this in one answer
OLD_POS = 60.0    # a position older than this when adsb.fi made the list is left out
BIGGEST = 60 * 1024 * 1024
LONGEST = 25.0    # seconds one answer from adsb.fi may take
NETS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10",
    "::1/128", "fc00::/7", "fe80::/10")]


def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def txt(v, n):
    return "".join(c for c in v if c.isprintable()).strip()[:n] if isinstance(v, str) else ""


def pack(j):
    """adsb.fi's list as short rows: hex, lat, lon, track, speed, altitude, callsign, reg, type,
    category, position age, military, climb, spread (0 to 1, for even thinning)"""
    rows = []
    for a in j.get("ac") or j.get("aircraft") or []:
        if not isinstance(a, dict):
            continue
        hx, lat, lon, seen = txt(a.get("hex"), 8).lower(), num(a.get("lat")), num(a.get("lon")), num(a.get("seen_pos")) or 0
        if not hx or lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180) or seen > OLD_POS:
            continue
        alt = a.get("alt_baro")
        alt = "ground" if alt == "ground" else num(alt)
        if alt is None:
            alt = num(a.get("alt_geom"))
        trk = num(a.get("track"))
        if trk is None:
            trk = num(a.get("true_heading"))
        try:
            spread = (int(hx.lstrip("~"), 16) * 2654435761 % 4294967296) / 4294967296
        except ValueError:
            continue
        rate = num(a.get("baro_rate"))
        if rate is None:
            rate = num(a.get("geom_rate"))
        rows.append((hx, round(lat, 5), round(lon, 5), trk, num(a.get("gs")), alt, txt(a.get("flight"), 8), txt(a.get("r"), 12),
                     txt(a.get("t"), 4), txt(a.get("category"), 2), round(seen, 1), int(num(a.get("dbFlags")) or 0) & 1, rate, spread))
    return rows


class Store:
    def __init__(self):
        self.lock = threading.Condition()
        self.busy = False
        self.rows, self.at, self.tried, self.asked, self.why = None, 0.0, -1e9, 0.0, "not asked yet"

    def fetch(self):
        req = urllib.request.Request(SOURCE, headers={"User-Agent": "TALLY-1090 network view (personal feeder)", "Accept-Encoding": "gzip"})
        end = time.monotonic() + LONGEST     # for the whole answer, however slowly it drips in
        with urllib.request.urlopen(req, timeout=10) as r:
            parts, size = [], 0
            while True:
                part = r.read1(65536)
                if not part:
                    break
                parts.append(part)
                size += len(part)
                if size > BIGGEST or time.monotonic() > end:
                    raise ValueError("answer too big or too slow")
            raw = b"".join(parts)
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read(BIGGEST + 1)
                if len(raw) > BIGGEST:
                    raise ValueError("answer too big")
        rows = pack(json.loads(raw))
        if not rows:
            raise ValueError("no planes in the answer")
        return rows

    def work(self):
        rows, why = None, ""
        try:
            rows = self.fetch()
        except Exception as e:
            why = type(e).__name__ + ": " + str(e)[:120]
            print("adsb.fi did not answer: " + why, flush=True)
        with self.lock:
            if rows is not None:
                self.rows, self.at = rows, time.monotonic()
            self.why, self.busy = why, False
            self.lock.notify_all()

    def get(self):
        """the rows and when they arrived; one thread at a time asks adsb.fi, and a screen waits
        for it only when there is no list yet"""
        with self.lock:
            now = self.asked = time.monotonic()
            if self.rows is not None and now - self.at > STALE:
                self.rows = None
            if not self.busy and now - self.tried >= GAP:
                self.tried, self.busy = now, True
                threading.Thread(target=self.work, daemon=True).start()
            # a list one round old is worth a short wait for the new one, no list a long one
            fresh = self.rows is not None and now - self.at < GAP
            if self.busy and not fresh:
                self.lock.wait_for(lambda: not self.busy, 3 if self.rows is not None else LONGEST + 10)
            return self.rows, self.at, self.tried, self.why

    def tidy(self):
        while True:
            time.sleep(60)
            with self.lock:
                if self.rows is not None and time.monotonic() - self.asked > IDLE:
                    self.rows = None


STORE = Store()


def view(rows, s, w, n, e, most, ground):
    """planes in the box; w > e means the box crosses the date line"""
    out = [r for r in rows if s <= r[1] <= n and ((w <= r[2] <= e) if w <= e else (r[2] >= w or r[2] <= e)) and (ground or r[5] != "ground")]
    total = len(out)
    if total > most:   # thin evenly, and keep the same planes from one answer to the next
        out.sort(key=lambda r: r[13])
        out = out[:most]
    return total, [r[:13] for r in out]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "TALLY-net", ""
    timeout = 20

    def log_message(self, *a):
        pass

    def answer(self, code, obj):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(code)
        if len(body) > 1000 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, 4)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            ip = ipaddress.ip_address(self.client_address[0].split("%")[0])
            ip = getattr(ip, "ipv4_mapped", None) or ip
            if not any(ip.version == k.version and ip in k for k in NETS):
                return self.answer(403, {"error": "home and Tailscale addresses only"})
            u = urlsplit(self.path)
            if u.path == "/status":     # never asks adsb.fi
                return self.answer(200, {"ok": True, "planes": len(STORE.rows or ()), "last_problem": STORE.why})
            if u.path == "/memory":     # the station's own records, for the TALLY DECK (tally_memory.py)
                try:
                    with open(MEMORY + ("/now.json" if u.query == "now" else "/all.json"), encoding="utf-8") as f:
                        return self.answer(200, json.load(f))
                except (OSError, ValueError):
                    return self.answer(503, {"error": "no station memory"})
            if u.path != "/planes":
                return self.answer(404, {"error": "unknown address"})
            q = parse_qs(u.query)
            try:
                s, w, n, e = [float(x) for x in q["box"][0].split(",")]
                most = max(1, min(MOST, int(q.get("most", ["1500"])[0])))
                if not all(map(math.isfinite, (s, w, n, e))) or s > n or abs(w) > 180 or abs(e) > 180:
                    raise ValueError
            except (KeyError, ValueError):
                return self.answer(400, {"error": "box must be south,west,north,east"})
            rows, at, tried, why = STORE.get()
            t = time.monotonic()
            wait = round(max(1.0, GAP - (t - tried)), 1)
            if rows is None:
                return self.answer(503, {"error": "adsb.fi did not answer", "why": why, "next": wait})
            total, planes = view(rows, s, w, n, e, most, q.get("ground", ["0"])[0] == "1")
            self.answer(200, {"source": "adsb.fi", "age": round(t - at, 1), "next": wait, "total": total, "planes": planes})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        print("a request failed: " + repr(sys.exc_info()[1]), flush=True)


if __name__ == "__main__":
    threading.Thread(target=STORE.tidy, daemon=True).start()
    print("TALLY 1090 network view helper on port " + str(PORT), flush=True)
    Server(("0.0.0.0", PORT), Handler).serve_forever()
