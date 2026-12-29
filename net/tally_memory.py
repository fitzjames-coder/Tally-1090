#!/usr/bin/env python3
"""TALLY 1090 station memory, for TALLY STATION.

Reads the station's own records once a minute and leaves two small files for the map:

  now.json   the planes heard in the last minutes: on how many days, when last, spotted or not,
             plus the day so far (the today panel)
  all.json   the same facts for every airframe in the records, for the TALLY DECK, which hears
             planes far from home; written once an hour

- Only reads: the census and daily folders, TALLY ART's spotted list, readsb's aircraft file and
  the graphs1090 database. Never writes to any of them and never touches art-data.json.
- Writes only to its own folder in memory (/run/tally-memory), so nothing goes to the SD card.
- Opens no network connection. Standard library only.
"""
import csv, datetime, glob, json, os, re, subprocess, time

REC = os.environ.get("TALLY_REC", "/home/fitz-james/records")
SPOTTED = os.environ.get("TALLY_SPOTTED", "/var/www/html/showcase/spotted.json")
AIRCRAFT = os.environ.get("TALLY_AIRCRAFT", "/run/readsb/aircraft.json")
RRD = os.environ.get("TALLY_RRD", "/run/collectd/localhost/dump1090-localhost")
OUT = os.environ.get("TALLY_OUT", "/run/tally-memory")
HEARD_S = 600     # planes heard in the last ten minutes go into now.json
DAY_FILE = re.compile(r"census-(\d{4}-\d\d-\d\d)\.csv$")
said = {}
CATS = ("AIRLINER", "GA", "HELICOPTER", "CARGO", "MILITARY", "UNRESOLVED")


def say(what, text):
    """one line in the journal, only when it is different from the last one about the same thing"""
    if said.get(what) != text:
        said[what] = text
        print(what + ": " + text, flush=True)


def day_rows(path):
    """hex -> (registration, category) of one census day; a file being replaced reads as it was"""
    out = {}
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        for r in csv.reader(line.replace("\0", "") for line in f):
            if len(r) >= 3 and re.fullmatch(r"[0-9a-fA-F]{6}", r[1]):
                out[r[1].lower()] = (r[0].strip().upper(), r[2].strip().upper())
    return out


def past_files(today):
    """every census file before today with its time and size, to see when one was still being finished"""
    out = []
    for p in sorted(glob.glob(os.path.join(REC, "census", "census-*.csv"))):
        m = DAY_FILE.search(p)
        if m and m.group(1) < today:
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append((m.group(1), p, st.st_mtime_ns, st.st_size))
    return out


class Past:
    """every census day before today: hex -> [days heard, last day]"""
    def __init__(self, today, files):
        self.today, self.files, self.planes, self.days = today, files, {}, []
        for day, p, _, _ in files:
            try:
                rows = day_rows(p)
            except (OSError, csv.Error, ValueError) as e:
                say("census " + day, "left out, " + str(e))
                continue
            if rows:
                self.days.append(day)
            for h in rows:
                v = self.planes.setdefault(h, [0, ""])
                v[0] += 1
                v[1] = day


class Spotted:
    """registration -> [last spotted, airport or how many]; read again only when the file changes"""
    def __init__(self):
        self.stamp, self.by, self.dated = None, {}, ""

    def load(self):
        try:
            st = os.stat(SPOTTED)
            if (st.st_mtime_ns, st.st_size) == self.stamp:
                return
            with open(SPOTTED, encoding="utf-8") as f:
                src = json.load(f).get("spotted") or {}
            by = {}
            for reg, v in src.items():
                if not isinstance(v, dict):
                    continue
                a = v.get("airports")
                ports = {str(x)[:4].upper() for x in a if x} if isinstance(a, list) else set()
                last = str(v.get("last") or "")
                by[str(reg).strip().upper()] = [last if re.fullmatch(r"\d{4}-\d\d-\d\d", last) else "",
                                                min(ports) if len(ports) == 1 else str(len(ports)) + " airports" if ports else ""]
            self.by, self.stamp = by, (st.st_mtime_ns, st.st_size)
            self.dated = datetime.date.fromtimestamp(st.st_mtime).isoformat()
            say("spotted list", str(len(by)) + " planes")
        except (OSError, ValueError, AttributeError) as e:
            say("spotted list", "not read, " + str(e))


def tracks(name, start, end):
    """planes picked up per hour, from graphs1090's per-second rate"""
    hours = [0.0] * 24
    try:
        o = subprocess.run(["rrdtool", "fetch", os.path.join(RRD, name), "AVERAGE", "-r", "60", "-s", str(start), "-e", str(end)],
                           capture_output=True, text=True, timeout=20, env={**os.environ, "LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    prev, got = None, False
    for line in o.splitlines():
        t, colon, v = line.partition(":")
        if not colon or not t.strip().isdigit():
            continue
        t, step = int(t), 60 if prev is None else int(t) - prev
        prev = t
        try:
            rate = float(v.split()[0])
        except (ValueError, IndexError):
            continue
        if rate == rate and start < t <= end:
            hours[datetime.datetime.fromtimestamp(t - 1).hour] += rate * step
            got = True
    return hours if got else None


def hours_today(now):
    start = int(datetime.datetime.combine(now.date(), datetime.time()).timestamp())
    end = int(now.timestamp())
    a = tracks("dump1090_tracks-all.rrd", start, end)
    if not a:
        return None
    s = tracks("dump1090_tracks-single_message.rrd", start, end) or [0.0] * 24
    return [max(0, round(x - y)) for x, y in zip(a, s)]


def load(path):
    """a JSON object from another program, or an empty one"""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def extremes(today):
    d, out = load(os.path.join(REC, "daily", "today-extremes.json")), {}
    if d.get("date") == today:
        for k in ("furthest", "highest", "lowest"):
            e = d.get(k)
            if isinstance(e, dict) and e.get("known") and isinstance(e.get("value"), (int, float)):
                out[k] = [str(e.get("registration") or e.get("callsign") or str(e.get("hex") or "").upper()), e["value"], str(e.get("type_code") or "")]
    return out


def heard_now():
    """hex -> registration of the planes readsb heard in the last minutes"""
    out, planes = {}, load(AIRCRAFT).get("aircraft")
    for a in planes if isinstance(planes, list) else []:
        if isinstance(a, dict) and isinstance(a.get("hex"), str) and a["hex"][:1] != "~" and isinstance(a.get("seen"), (int, float)) and a["seen"] <= HEARD_S:
            out[a["hex"].lower()] = str(a.get("r") or "").strip().upper()
    return out


def save(name, obj):
    tmp = os.path.join(OUT, "." + name)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(OUT, name))


def head(past, now, spotted):
    return {"v": 1, "date": past.today, "utc_offset": int(now.astimezone().utcoffset().total_seconds()), "updated": int(now.timestamp()), "since": past.days[0] if past.days else past.today, "spotted_list": spotted.dated}


def fact(past, today, hx):
    """[days heard with today, last day before today or "", 1 if heard today]"""
    v = past.planes.get(hx)
    return [(v[0] if v else 0) + (hx in today), v[1] if v else "", int(hx in today)]


def write_now(past, today, spotted, now):
    planes, marks = {}, {}
    for h, r in heard_now().items():
        if h in past.planes or h in today:
            planes[h] = fact(past, today, h)
        for reg in (r, today[h][0] if h in today else ""):
            if reg in spotted.by:
                marks[reg] = spotted.by[reg]
    cats = dict.fromkeys(CATS, 0)
    for reg, c in today.values():
        cats[c if c in cats else "UNRESOLVED"] += 1
    new = sum(1 for h in today if h not in past.planes)
    out = head(past, now, spotted)
    out.update(planes=planes, spotted=marks, today={
        "aircraft": len(today), "new": new, "back": len(today) - new, "spotted": sum(1 for reg, c in today.values() if reg in spotted.by),
        "cats": [cats[c] for c in CATS], "hours": hours_today(now), **extremes(past.today)})
    save("now.json", out)


def write_all(past, today, spotted, now):
    out = head(past, now, spotted)
    out.update(planes={h: fact(past, today, h) for h in {**past.planes, **today}}, spotted=spotted.by)
    save("all.json", out)


def main():
    spotted, past, all_at = Spotted(), None, 0.0
    once = bool(os.environ.get("TALLY_ONCE"))
    while True:
        now = datetime.datetime.now()
        day = now.date().isoformat()
        try:
            files = past_files(day)
            if past is None or past.today != day or past.files != files:    # a new day, or yesterday's file was finished late
                past, all_at = Past(day, files), 0.0
                say("census", str(len(past.days)) + " days, " + str(len(past.planes)) + " airframes")
            spotted.load()
            try:
                today = day_rows(os.path.join(REC, "census", "census-" + day + ".csv"))
            except FileNotFoundError:
                today = {}
            write_now(past, today, spotted, now)
            if time.monotonic() - all_at >= 3600 or not all_at:
                write_all(past, today, spotted, now)
                all_at = time.monotonic()
        except Exception as e:
            say("this minute did not work", type(e).__name__ + ", " + str(e))
            if once:
                raise
        if once:
            return
        time.sleep(60 - (time.time() - 20) % 60)    # 20 seconds past the minute, after the samplers


if __name__ == "__main__":
    main()
