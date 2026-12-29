"""Live arrivals for any transit agency that publishes GTFS and GTFS Realtime."""
import csv
import hashlib
import io
import ipaddress
import json
import math
import os
import socket
import sqlite3
import threading
import time
import zipfile
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import certifi
import urllib3
from google.transit import gtfs_realtime_pb2

import transit

CATALOG_URL = "https://files.mobilitydatabase.org/feeds_v2.csv"
CATALOG_FILE = transit.DATA / "feeds_v2.csv"
SCHEDULES = transit.DATA / "schedules"
SCHEDULES.mkdir(exist_ok=True)
SAVED_FILE = transit.DATA / "my_feeds.json"  # feeds added in chat; only on your own computer
MB = 1024 * 1024
MAX_SCHEDULES = 15              # oldest are deleted first
IN_LINK, IN_HEADER = 1, 2       # where an agency wants its key

BUILT_IN = [
    {"id": "ny-ace", "name": "New York subway: A, C, E and shuttles", "place": "New York, New York",
     "rt": transit.FEED_URL, "schedule": transit.SCHEDULE_URL, "box": (40.5, -74.05, 40.92, -73.7)},
    {"id": "boston", "name": "MBTA", "place": "Boston, Massachusetts",
     "rt": "https://cdn.mbta.com/realtime/TripUpdates.pb",
     "schedule": "https://cdn.mbta.com/MBTA_GTFS.zip", "box": (41.6, -71.9, 42.8, -70.6)},
    {"id": "bart", "name": "BART", "place": "San Francisco Bay Area, California",
     "rt": "http://api.bart.gov/gtfsrt/tripupdate.aspx",
     "schedule": "https://www.bart.gov/dev/schedules/google_transit.zip",
     "box": (37.3, -122.6, 38.05, -121.7)},
    {"id": "chicago", "name": "CTA", "place": "Chicago, Illinois",
     "rt": "https://transitdata.transitchicago.com/GtfsRealtime/TripUpdates.pb",
     "schedule": "https://www.transitchicago.com/downloads/sch_data/google_transit.zip",
     "key_in": IN_LINK, "key_name": "key",
     "key_help": "https://www.transitchicago.com/developers/gtfsrealtimeapply/",
     "box": (41.64, -87.95, 42.08, -87.52)},
]


class FeedError(Exception):
    """A problem to show the user. status is 'error', 'needs_key' or 'loading'."""
    def __init__(self, message, status="error"):
        super().__init__(message)
        self.status = status


# ---------- safe downloads ----------
def public_ip(host, port):
    """Look up a host, refusing private addresses so links can't reach internal systems."""
    try:
        found = {a[4][0] for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        raise FeedError("That site can't be found. Check the link.") from None
    ips = [ipaddress.ip_address(a.split("%")[0]) for a in found]
    ips = [getattr(ip, "ipv4_mapped", None) or ip for ip in ips]
    if not ips or not all(ip.is_global and not ip.is_multicast for ip in ips):
        raise FeedError("That link isn't a public web address.")
    return str(min(ips, key=lambda ip: ip.version))


def download(url, headers, limit, write):
    """GET a public link and pass the body to write() in pieces."""
    for _ in range(5):
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port or {"https": 443, "http": 80}[parts.scheme]
        except (KeyError, ValueError):
            raise FeedError("Links must start with https:// or http://") from None
        if not host or port not in (80, 443):
            raise FeedError("That link isn't a normal web address.")
        ip = public_ip(host, port)
        # Connect to the exact address that was checked, while still verifying the site's name.
        options = {"timeout": urllib3.Timeout(connect=10, read=30), "retries": False}
        if parts.scheme == "https":
            pool = urllib3.HTTPSConnectionPool(ip, port, server_hostname=host, assert_hostname=host,
                                               ca_certs=certifi.where(), **options)
        else:
            pool = urllib3.HTTPConnectionPool(ip, port, **options)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        try:
            with pool, pool.request("GET", path, redirect=False, preload_content=False, headers={
                    "Host": parts.netloc.rsplit("@")[-1], "User-Agent": "transit-mcp", **headers}) as r:
                if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                    target = urljoin(url, r.headers["Location"])
                    if urlsplit(target).netloc != parts.netloc:
                        headers = {}  # never pass a key on to another site
                    url = target
                    continue
                if r.status >= 400:
                    text = r.read(3000).decode("utf-8", "replace").lower()
                    if r.status in (401, 403) or "key" in text or "token" in text:
                        raise FeedError("This agency needs an API key.", "needs_key")
                    raise FeedError(f"The transit site answered with error {r.status}.")
                size, deadline = 0, time.time() + 300
                while piece := r.read(MB):
                    size += len(piece)
                    if size > limit or time.time() > deadline:
                        raise FeedError("That file is too large or too slow to download.")
                    write(piece)
                return
        except urllib3.exceptions.HTTPError:
            raise FeedError("The transit site isn't answering. Try again soon.") from None
    raise FeedError("That link redirects too many times.")


# ---------- finding an agency ----------
_catalog = {"at": 0.0, "feeds": [], "ok": False}
_catalog_lock = threading.Lock()


def read_catalog(lines):
    """US trip-update feeds from the Mobility Database list, joined to their schedules."""
    def get(row, *names):
        return next((row[n].strip() for n in names if row.get(n)), "")
    rows = [r for r in csv.DictReader(lines)
            if get(r, "location.country_code") == "US" and get(r, "status") in ("", "active")]
    kind = lambda r: get(r, "data_type").replace("-", "_")
    ident = lambda r: get(r, "id", "mdb_source_id")
    schedules = {ident(r): r for r in rows if kind(r) == "gtfs"}
    feeds, known = [], {plain(f["rt"]) for f in BUILT_IN}
    for r in rows:
        static = next((schedules[s] for s in get(r, "static_reference").split("|") if s in schedules), None)
        link = get(r, "urls.direct_download")
        if (kind(r) != "gtfs_rt" or "tu" not in get(r, "entity_type").split("|")
                or not link or static is None or plain(link) in known):
            continue
        where = ", ".join(filter(None, (get(static, "location.municipality"),
                                        get(static, "location.subdivision_name"))))
        try:
            box = tuple(float(get(static, f"location.bounding_box.{n}")) for n in (
                "minimum_latitude", "minimum_longitude", "maximum_latitude", "maximum_longitude"))
        except ValueError:
            box = None
        auth = get(r, "urls.authentication_type")
        feeds.append({
            "id": ident(r), "place": where, "box": box, "rt": link,
            "name": " ".join(filter(None, (get(r, "provider"), get(r, "name")))),
            "schedule": get(static, "urls.latest", "urls.direct_download"),
            "key_in": int(float(auth)) if auth in ("1", "2", "1.0", "2.0") else 0,
            "key_name": get(r, "urls.api_key_parameter_name"),
            "key_help": get(r, "urls.authentication_info", "urls.authentication_info_url")})
    return feeds


def catalog():
    """Built-in cities plus the Mobility Database, refreshed weekly."""
    with _catalog_lock:
        if time.time() - _catalog["at"] > (86400 if _catalog["ok"] else 600):
            try:
                if not CATALOG_FILE.exists() or time.time() - CATALOG_FILE.stat().st_mtime > 7 * 86400:
                    data = io.BytesIO()
                    download(CATALOG_URL, {}, 50 * MB, data.write)
                    CATALOG_FILE.write_bytes(data.getvalue())
            except FeedError as error:
                transit.log("City list not refreshed:", error)
            try:
                with open(CATALOG_FILE, encoding="utf-8-sig", newline="") as f:
                    _catalog.update(feeds=read_catalog(f), ok=True)
            except (OSError, csv.Error, UnicodeDecodeError):
                _catalog["ok"] = False
            _catalog["at"] = time.time()
        return saved_feeds() + BUILT_IN + _catalog["feeds"], _catalog["ok"]


def saved_feeds():
    try:
        return json.loads(SAVED_FILE.read_text())
    except (OSError, ValueError):
        return []


def save_feed(spec, name="", place=""):
    """Test a feed the user pasted in chat, then keep it with its key on this computer."""
    result = check(spec)
    if result["status"] not in ("ok", "loading"):
        return result
    feed, key = resolve(spec)
    feed = {**feed, "id": "mine-" + hashlib.sha256(plain(feed["rt"]).encode()).hexdigest()[:10],
            "name": name or feed["name"], "place": place or feed.get("place", ""),
            "key": key, "mine": True, "custom": False, "box": feed.get("box")}
    others = [f for f in saved_feeds() if f["id"] != feed["id"]]
    part = SAVED_FILE.with_suffix(".part")
    part.unlink(missing_ok=True)
    with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump(others + [feed], f, indent=2)
    part.replace(SAVED_FILE)
    return {**result, "id": feed["id"], "name": feed["name"]}


def free_places():
    """Agencies that work without asking for a key, for the drop-down."""
    feeds, complete = catalog()
    return [{"id": f["id"], "name": f["name"], "place": f["place"], "mine": bool(f.get("mine"))}
            for f in feeds if f.get("mine") or not f.get("key_in")], complete


def find_places(text="", lat=None, lon=None):
    """Agencies by city, state or name, or the ones that cover a location."""
    feeds, complete = catalog()
    if lat is not None:
        def area(f):
            return (f["box"][2] - f["box"][0]) * (f["box"][3] - f["box"][1])
        feeds = sorted((f for f in feeds if f["box"] and f["box"][0] <= lat <= f["box"][2]
                        and f["box"][1] <= lon <= f["box"][3]), key=area)
    else:
        words = text.lower().replace(",", " ").split()
        feeds = [f for f in feeds if all(w in f"{f['name']} {f['place']}".lower() for w in words)]
    return [{"id": f["id"], "name": f["name"], "place": f["place"],
             "needs_key": bool(f.get("key_in")) and not f.get("key")} for f in feeds[:25]], complete


def plain(url, without=""):
    """A link without http(s) and without its key, for comparing."""
    parts = urlsplit(url.strip())
    query = sorted((k, v) for k, v in parse_qsl(parts.query) if k != without)
    return f"{(parts.hostname or '').lower()}{parts.path.rstrip('/')}?{urlencode(query)}"


def without_key(url):
    """A pasted link with anything that looks like a key taken out, safe to share."""
    parts = urlsplit(url.strip())
    secret = ("key", "token", "auth", "secret", "appid", "app_id", "password")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not any(s in k.lower() for s in secret)]
    return urlunsplit(parts._replace(query=urlencode(query)))


def resolve(spec):
    """Turn what the page sent into (feed, key). A known pasted link fills in the rest itself."""
    key = str(spec.get("key") or "").strip()
    feeds = catalog()[0]
    if spec.get("id"):
        feed = next((f for f in feeds if f["id"] == spec["id"]), None)
        if not feed:
            raise FeedError("That agency isn't in the list any more. Pick another.")
        return feed, key or feed.get("key", "")
    link = str(spec.get("rt") or "").strip()
    if not link:
        raise FeedError("Paste the agency's realtime link.")
    for f in feeds:
        name = f.get("key_name") or ""
        if plain(link, name) == plain(f["rt"], name):
            return f, key or dict(parse_qsl(urlsplit(link).query)).get(name, "") or f.get("key", "")
    return {"id": None, "name": urlsplit(link).hostname or "Your link", "rt": link,
            "schedule": str(spec.get("schedule") or "").strip(),
            "key_in": IN_HEADER if spec.get("key_in") == "header" else IN_LINK,
            "key_name": str(spec.get("key_name") or "api_key").strip(), "custom": True}, key


# ---------- live updates ----------
_live = OrderedDict()
_live_lock = threading.Lock()


def with_key(feed, key):
    url, headers = feed["rt"], {}
    if key and any(c in key + feed["key_name"] for c in "\r\n"):
        raise FeedError("That key isn't valid.")
    if key and feed.get("key_in") == IN_HEADER:
        headers[feed["key_name"]] = key
    elif key and feed.get("key_name"):
        parts = urlsplit(url)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                 if k != feed["key_name"]]
        url = urlunsplit(parts._replace(query=urlencode(query + [(feed["key_name"], key)])))
    return url, headers


def live_updates(feed, key):
    """Every trip in the live feed, by trip id. Cached for 30 seconds."""
    if feed.get("key_in") and not key and not feed.get("custom"):
        raise FeedError("This agency needs a free API key.", "needs_key")
    url, headers = with_key(feed, key)
    # Keys stay in memory only, and only as part of this fingerprint.
    name = hashlib.sha256(json.dumps([url, headers]).encode()).hexdigest()
    with _live_lock:
        entry = _live.setdefault(name, {"at": 0.0, "trips": {}, "lock": threading.Lock()})
        _live.move_to_end(name)
        while len(_live) > 30:
            _live.popitem(last=False)
    with entry["lock"]:
        if time.time() - entry["at"] > 30:
            data = io.BytesIO()
            download(url, headers, 40 * MB, data.write)
            entry.update(trips=read_updates(data.getvalue()), at=time.time())
        return entry["trips"]


def read_updates(content):
    if content[:2] == b"PK":
        raise FeedError("That's a schedule file. Paste it as the schedule link, "
                        "and use the agency's GTFS Realtime trip updates link here.")
    message = gtfs_realtime_pb2.FeedMessage()
    try:
        message.ParseFromString(content)
        if not message.header.gtfs_realtime_version:
            raise ValueError
    except Exception:
        text = content[:3000].decode("utf-8", "replace").lower()
        if "api key" in text or "apikey" in text or "api_key" in text or "unauthorized" in text:
            raise FeedError("This agency needs an API key.", "needs_key") from None
        raise FeedError("That link isn't a GTFS Realtime feed. Look for one called "
                        "'trip updates', often ending in .pb") from None
    trips = defaultdict(list)
    for entity in message.entity:
        if not entity.HasField("trip_update"):
            continue
        update, stops = entity.trip_update, []
        for s in update.stop_time_update:
            event = s.arrival if s.HasField("arrival") else s.departure
            has_event = s.HasField("arrival") or s.HasField("departure")
            stops.append({"seq": s.stop_sequence if s.HasField("stop_sequence") else None,
                          "stop": s.stop_id, "time": event.time or None,
                          "delay": event.delay if has_event and event.HasField("delay") else None,
                          "skipped": s.schedule_relationship == 1})
        trips[update.trip.trip_id].append({
            "day": update.trip.start_date, "route": update.trip.route_id,
            "canceled": update.trip.schedule_relationship in (3, 7), "stops": stops,
            "delay": update.delay if update.HasField("delay") else None})
    if message.entity and not trips:
        raise FeedError("That feed has no arrival times. Use the agency's 'trip updates' link, "
                        "not vehicle positions or alerts.")
    return dict(trips)


# ---------- schedules ----------
_builder = ThreadPoolExecutor(max_workers=1)
_builds = {}                    # schedule link -> "loading" or an error message
_builds_lock = threading.Lock()


def seconds(text):
    h, m, s = text.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def add_walks(con, transfers):
    """Changes between stations: the agency's own list, plus stations under 200 metres apart."""
    station = dict(con.execute("SELECT id, station FROM stops").fetchall())
    for r in transfers:
        a, b = station.get(r["from_stop_id"]), station.get(r["to_stop_id"])
        if a and b and r["transfer_type"] != "3" and not r["from_trip_id"] and not r["from_route_id"]:
            wait = r["min_transfer_time"].strip()
            con.execute("INSERT OR IGNORE INTO walks VALUES(?,?,?)", (a, b, max(60, int(wait)) if wait.isdigit() else 180))
    grid = defaultdict(list)
    places = [p for p in con.execute("SELECT id, lat, lon FROM stations").fetchall() if p[1] and p[2]]
    for p in places:
        grid[int(p[1] * 400), int(p[2] * 300)].append(p)
    for a, lat, lon in places:
        y, x = int(lat * 400), int(lon * 300)
        for b, lat2, lon2 in (p for i in (-1, 0, 1) for j in (-1, 0, 1) for p in grid.get((y + i, x + j), ())):
            metres = 111_000 * ((lat - lat2) ** 2 + ((lon - lon2) * math.cos(math.radians(lat))) ** 2) ** 0.5
            if a != b and metres < 200:
                con.execute("INSERT OR IGNORE INTO walks VALUES(?,?,?)", (a, b, 60 + round(metres / 1.2)))


def build_schedule(url, path):
    """Load a GTFS zip into a small database with only the trips for the next few days."""
    raw, part = path.with_suffix(".zip"), path.with_suffix(".part")
    part.unlink(missing_ok=True)
    try:
        with open(raw, "wb") as f:
            download(url, {}, 200 * MB, f.write)
        with zipfile.ZipFile(raw) as z, closing(sqlite3.connect(part)) as con:
            names = {i.filename.rsplit("/", 1)[-1]: i.filename for i in z.infolist()}
            if sum(i.file_size for i in z.infolist()) > 3000 * MB:
                raise FeedError("That schedule is too large.")
            if not {"stops.txt", "trips.txt", "stop_times.txt", "routes.txt"} <= names.keys():
                raise FeedError("That schedule link isn't a GTFS file.")

            def rows(name):
                if name in names:
                    with z.open(names[name]) as f, io.TextIOWrapper(f, "utf-8-sig", "replace", newline="") as t:
                        reader = csv.reader(iter(lambda: t.readline(100_000), ""), skipinitialspace=True)
                        head = [h.strip() for h in next(reader, [])]
                        for r in reader:
                            yield defaultdict(str, zip(head, r))

            zone = next((r["agency_timezone"].strip() for r in rows("agency.txt")), "") or "America/New_York"
            today = datetime.now(ZoneInfo(zone))
            days = [today + timedelta(days=n) for n in (-1, 0, 1, 2)]
            active = {d.strftime("%Y%m%d"): set() for d in days}
            for r in rows("calendar.txt"):
                for d in days:
                    day = d.strftime("%Y%m%d")
                    if r["start_date"] <= day <= r["end_date"] and r[d.strftime("%A").lower()] == "1":
                        active[day].add(r["service_id"])
            for r in rows("calendar_dates.txt"):
                if r["date"] in active:
                    (active[r["date"]].add if r["exception_type"] == "1"
                     else active[r["date"]].discard)(r["service_id"])
            services = set().union(*active.values())

            con.executescript("""
                PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
                CREATE TABLE info(zone TEXT);
                CREATE TABLE colors(route TEXT PRIMARY KEY, color TEXT);
                CREATE TABLE walks(a TEXT, b TEXT, seconds INT, PRIMARY KEY(a, b)) WITHOUT ROWID;
                CREATE TABLE names(id TEXT PRIMARY KEY, route TEXT);
                CREATE TABLE running(day TEXT, service TEXT, PRIMARY KEY(day, service));
                CREATE TABLE stops(id TEXT PRIMARY KEY, name TEXT, station TEXT, lat REAL, lon REAL);
                CREATE TABLE trips(n INTEGER PRIMARY KEY, id TEXT, route TEXT, service TEXT, toward TEXT, last INT);
                CREATE TABLE times(trip INT, seq INT, stop TEXT, at INT, PRIMARY KEY(trip, seq)) WITHOUT ROWID;""")
            con.execute("INSERT INTO info VALUES(?)", (zone,))
            con.executemany("INSERT INTO running VALUES(?,?)", ((d, s) for d, ss in active.items() for s in ss))

            def number(text):
                try:
                    return float(text)
                except ValueError:
                    return None
            con.executemany("INSERT OR IGNORE INTO stops VALUES(?,?,?,?,?)", (
                (r["stop_id"], r["stop_name"], r["parent_station"] or r["stop_id"],
                 number(r["stop_lat"]), number(r["stop_lon"])) for r in rows("stops.txt")))
            routes = {}
            for r in rows("routes.txt"):
                routes[r["route_id"]] = r["route_short_name"] or r["route_long_name"] or r["route_id"]
                con.execute("INSERT OR IGNORE INTO names VALUES(?,?)", (r["route_id"], routes[r["route_id"]]))
                con.execute("INSERT OR IGNORE INTO colors VALUES(?,?)",
                            (routes[r["route_id"]], r["route_color"].strip().lstrip("#")))
            trips = {}

            def trip_rows():
                for r in rows("trips.txt"):
                    if r["service_id"] in services and r["trip_id"] not in trips:
                        trips[r["trip_id"]] = len(trips)
                        yield (trips[r["trip_id"]], r["trip_id"], routes.get(r["route_id"], r["route_id"]),
                               r["service_id"], r["trip_headsign"])
            con.executemany("INSERT INTO trips(n, id, route, service, toward) VALUES(?,?,?,?,?)", trip_rows())

            def time_rows():
                for r in rows("stop_times.txt"):
                    if r["trip_id"] in trips and r["stop_id"]:
                        when = r["arrival_time"].strip() or r["departure_time"].strip()
                        yield (trips[r["trip_id"]], int(r["stop_sequence"]), r["stop_id"],
                               seconds(when) if when else None)
            con.executemany("INSERT OR IGNORE INTO times VALUES(?,?,?,?)", time_rows())
            con.executescript("""
                CREATE INDEX times_stop ON times(stop, at);
                CREATE INDEX trips_id ON trips(id);
                CREATE INDEX stops_station ON stops(station);
                UPDATE trips SET last = (SELECT MAX(seq) FROM times WHERE trip = n);
                UPDATE trips SET toward = COALESCE((SELECT s.name FROM times t JOIN stops s ON s.id = t.stop
                    WHERE t.trip = n AND t.seq = last), '') WHERE toward = '';
                CREATE TABLE stations AS SELECT s.station AS id, COALESCE(p.name, s.name) AS name,
                    COALESCE(p.lat, s.lat) AS lat, COALESCE(p.lon, s.lon) AS lon,
                    GROUP_CONCAT(DISTINCT r.route) AS routes
                    FROM (SELECT DISTINCT t.stop, trips.route FROM times t JOIN trips ON trips.n = t.trip) r
                    JOIN stops s ON s.id = r.stop LEFT JOIN stops p ON p.id = s.station GROUP BY s.station;""")
            add_walks(con, rows("transfers.txt"))
            con.commit()
        part.replace(path)
        for old in SCHEDULES.glob(path.name[:24] + "*.db"):
            if old != path:  # made by an earlier version
                old.unlink(missing_ok=True)
    finally:
        raw.unlink(missing_ok=True)
        part.unlink(missing_ok=True)
    for old in sorted(SCHEDULES.glob("*.db"), key=lambda p: p.stat().st_mtime)[:-MAX_SCHEDULES]:
        old.unlink(missing_ok=True)


def run_build(url, path):
    try:
        build_schedule(url, path)
        result = None
    except FeedError as error:
        result = "The schedule needs its own key, which isn't supported yet." \
            if error.status == "needs_key" else str(error)
    except (zipfile.BadZipFile, sqlite3.Error, csv.Error, ValueError, KeyError, OSError) as error:
        transit.log("Schedule not loaded:", type(error).__name__, error)
        result = "That schedule link couldn't be read as a GTFS zip."
    with _builds_lock:
        _builds.pop(url, None)
        if result:
            _builds[url] = (result, time.time())


def open_schedule(url):
    """The agency's schedule database. Builds it in the background the first time and daily."""
    if not url:
        raise FeedError("This link isn't in the city list, so it also needs the agency's "
                        "schedule link (GTFS zip) for stop names.", "needs_schedule")
    path = SCHEDULES / (hashlib.sha256(url.encode()).hexdigest()[:24] + "-4.db")  # -4: with line colors, names and walks
    ready = path.exists()
    if not ready or time.time() - path.stat().st_mtime > 20 * 3600:
        with _builds_lock:
            state = _builds.get(url)
            if state and state != "loading" and time.time() - state[1] > 60:
                state = None  # let a failed schedule be tried again after a minute
            if state is None:
                if sum(s == "loading" for s in _builds.values()) >= 5:
                    raise FeedError("Busy loading other cities. Trying again soon.", "loading")
                _builds[url] = "loading"
                _builder.submit(run_build, url, path)
                state = "loading"
        if not ready:
            if state == "loading":
                raise FeedError("Loading this agency's schedule. The first time can take "
                                "a few minutes.", "loading")
            raise FeedError(state[0])
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return closing(con)


# ---------- what the page asks for ----------
def check(spec):
    """Test a feed: does it work, does it need a key, is its schedule loaded?"""
    feed, key = resolve(spec)
    info = {"id": feed["id"], "name": feed["name"], "key_help": feed.get("key_help", ""),
            "custom": bool(feed.get("custom"))}
    try:
        live_updates(feed, key)
        with open_schedule(feed["schedule"]):
            pass
    except FeedError as error:
        message = str(error)
        if error.status == "needs_key" and key:
            message = "The agency didn't accept that key. New keys can take a while to start working."
        return {**info, "status": error.status, "message": message}
    # A key that was inside the pasted link goes back, so the browser can keep it with the rest.
    return {**info, "status": "ok", "key": "" if feed.get("mine") else key}


def find_stops(spec, text="", lat=None, lon=None):
    feed, _ = resolve(spec)
    with open_schedule(feed["schedule"]) as con:
        rows = con.execute("SELECT * FROM stations").fetchall()
    if feed["id"] == "ny-ace":
        served = {stop[:-1] for stops in transit.schedule()[2].values() for stop in stops}
        rows = [r for r in rows if r["id"] in served]
    exact = [r for r in rows if r["id"] == text]
    if exact:
        rows = exact
    elif lat is not None:
        def far(r):
            return (r["lat"] - lat) ** 2 + ((r["lon"] - lon) * 0.77) ** 2
        rows = sorted((r for r in rows if r["lat"] is not None and r["lon"] is not None), key=far)
    else:
        words = text.lower().split()
        rows = sorted((r for r in rows if all(w in (r["name"] or "").lower() for w in words)),
                      key=lambda r: r["name"] or "")
    return [{"id": r["id"], "name": r["name"], "routes": ", ".join(sorted(r["routes"].split(",")))[:80]}
            for r in rows[:20]]


def live_time(update, stops, seq, stop, planned, base):
    """Predicted arrival for one stop: (time or None, was it skipped)."""
    order = {s["stop"]: s["seq"] for s in reversed(stops)}
    carried = update["delay"]
    for u in update["stops"]:
        at = u["seq"] if u["seq"] is not None else order.get(u["stop"])
        if at is None or at > seq:
            continue
        if at == seq and u["skipped"]:
            return None, True
        if at == seq and u["time"]:
            return u["time"], False
        if u["delay"] is not None:
            carried = u["delay"]
        elif u["time"]:  # a delay at an earlier stop carries on to later ones
            due = next((s["at"] for s in stops if s["seq"] == at), None)
            carried = u["time"] - base - due if due is not None else carried
    return (base + planned + carried if carried is not None and planned is not None else None), False


def arrivals(spec, station):
    """The next arrivals at a stop, live where the agency reports them."""
    feed, key = resolve(spec)
    now, found = time.time(), []
    with open_schedule(feed["schedule"]) as con:
        zone = ZoneInfo(con.execute("SELECT zone FROM info").fetchone()[0])
        ids = [r["id"] for r in con.execute("SELECT id FROM stops WHERE station = ? OR id = ?", (station, station))]
        if not ids:
            raise FeedError("That stop isn't in the schedule any more. Pick it again.")

        names = dict(con.execute("SELECT id, route FROM names").fetchall())
        colors = dict(con.execute("SELECT route, color FROM colors").fetchall())

        def add(route, toward, at, delay, status):
            found.append({"route": route, "color": colors.get(route, ""), "toward": toward, "at": at, "status": status,
                          "delay_min": None if delay is None else round(delay / 60)})

        def state(delay):
            if delay is None:
                return "live"
            return "late" if delay >= 180 else "early" if delay <= -90 else "on_time"

        if feed["id"] == "ny-ace":  # its trip ids need the matching in transit.py
            for r in transit.live_rows():
                if r["stop_id"] in ids:
                    delay = None if r["delay_min"] is None else r["delay_min"] * 60
                    add(r["route"], r["direction"] + "bound", r["arrival"], delay, state(delay))
        else:
            live = live_updates(feed, key)
            marks = ",".join("?" * len(ids))
            sample = list(live)[:300]
            known = con.execute(f"SELECT COUNT(DISTINCT id) FROM trips WHERE id IN ({','.join('?' * len(sample))})",
                                sample).fetchone()[0] if sample else 0
            matched = not sample or known >= len(sample) * 0.2
            used = set()
            for back in (1, 0):
                day = datetime.fromtimestamp(now, zone) - timedelta(days=back)
                base = int(day.replace(hour=12, minute=0, second=0, microsecond=0).timestamp()) - 43200
                name = day.strftime("%Y%m%d")
                for r in con.execute(f"""
                        SELECT t.*, p.id, p.route, p.toward FROM times t JOIN trips p ON p.n = t.trip
                        JOIN running d ON d.service = p.service AND d.day = ?
                        WHERE t.stop IN ({marks}) AND t.at BETWEEN ? AND ? AND t.seq < p.last""",
                        (name, *ids, now - base - 5400, now - base + 7200)).fetchall():
                    update = next((u for u in live.get(r["id"], ()) if u["day"] in ("", name)), None)
                    due = base + r["at"]
                    if update is None:
                        if matched:
                            add(r["route"], r["toward"], due, None, "scheduled")
                        continue
                    used.add((r["id"], r["stop"]))
                    if update["canceled"]:
                        add(r["route"], r["toward"], due, None, "canceled")
                        continue
                    stops = con.execute("SELECT seq, stop, at FROM times WHERE trip = ?", (r["trip"],)).fetchall()
                    at, skipped = live_time(update, stops, r["seq"], r["stop"], r["at"], base)
                    if skipped:
                        add(r["route"], r["toward"], due, None, "skipped")
                    elif at is None:
                        add(r["route"], r["toward"], due, None, "scheduled")
                    else:
                        add(r["route"], r["toward"], at, at - due, state(at - due))
            for trip, updates in live.items():  # extra trips, and stops with no scheduled time
                for update in updates:
                    for u in update["stops"]:
                        if u["stop"] in ids and u["time"] and not u["skipped"] and (trip, u["stop"]) not in used:
                            t = con.execute("SELECT * FROM trips WHERE id = ?", (trip,)).fetchone()
                            last = u is update["stops"][-1] and len(update["stops"]) > 1
                            if last or update["canceled"]:
                                continue
                            end = con.execute("SELECT name FROM stops WHERE id = ?",
                                              (update["stops"][-1]["stop"],)).fetchone()
                            add(t["route"] if t else names.get(update["route"], update["route"]),
                                t["toward"] if t else end[0] if end else "", u["time"], None, "live")
    found = sorted((f for f in found if now - 30 <= f["at"] <= now + 7200), key=lambda f: f["at"])[:40]
    for f in found:
        f["minutes"] = max(0, int((f["at"] - now) // 60))
        f["at"] = datetime.fromtimestamp(f["at"], zone).strftime("%I:%M %p").lstrip("0")
    return {"arrivals": found, "updated": datetime.fromtimestamp(now, zone).strftime("%I:%M:%S %p").lstrip("0")}
