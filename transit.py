"""MTA data: schedule, live feed, delays and saved history."""
import csv
import io
import sqlite3
import sys
import threading
import time
import zipfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from google.transit import gtfs_realtime_pb2

FEED_URL = "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs-ace"
SHUTTLE_URL = FEED_URL.replace("gtfs-ace", "gtfs-bdfm")  # the Franklin shuttle travels in this one
SCHEDULE_URL = "https://rrgtfsfeeds.s3.amazonaws.com/gtfs_supplemented.zip"
ROUTES = {"A", "C", "E", "H", "FS"}  # the lines on the delay board
DATA = Path(__file__).resolve().parent / "data"
DB_PATH = DATA / "delays.db"
ZIP_PATH = DATA / "gtfs_supplemented.zip"
REFRESH_AFTER = 6 * 3600  # the MTA updates the schedule hourly; ours is renewed every 6 hours

NY = ZoneInfo("America/New_York")

DATA.mkdir(exist_ok=True)
lock = threading.RLock()  # the dashboard and the MCP tools share this data


def log(*args):
    print(*args, file=sys.stderr, flush=True)  # stdout belongs to the MCP connection


# ---------- schedule ----------
def to_seconds(hms):
    h, m, s = map(int, hms.split(":"))  # hours can pass 24 for late-night trips
    return h * 3600 + m * 60 + s


_schedule = {"checked": 0.0, "data": None}
_services = {}


def download_schedule():
    """Fetch the MTA schedule if ours is missing or old. Returns True if it changed."""
    if ZIP_PATH.exists() and time.time() - ZIP_PATH.stat().st_mtime < REFRESH_AFTER:
        return False
    try:
        response = requests.get(SCHEDULE_URL, timeout=60)
        response.raise_for_status()
        part = ZIP_PATH.with_suffix(".part")
        part.write_bytes(response.content)
        part.replace(ZIP_PATH)
        return True
    except requests.RequestException as error:
        if not ZIP_PATH.exists():
            raise
        log("Schedule refresh failed, using the saved copy:", error)
        return False


def schedule():
    """The current schedule, checked for a newer copy every 10 minutes."""
    with lock:
        if _schedule["data"] is None or time.time() - _schedule["checked"] > 600:
            if download_schedule() or _schedule["data"] is None:
                _schedule["data"] = load_schedule()
                _services.clear()
            _schedule["checked"] = time.time()
        return _schedule["data"]


def load_schedule():
    """Load stops, trips, stop times and service days for our routes."""
    with zipfile.ZipFile(ZIP_PATH) as z:
        def rows(name):
            if name not in z.namelist():
                return
            with z.open(name) as f:
                yield from csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))

        stops = {r["stop_id"]: r["stop_name"] for r in rows("stops.txt")}
        trips = {r["trip_id"]: r["service_id"] for r in rows("trips.txt")
                 if r["route_id"] in ROUTES}
        times = defaultdict(dict)
        for r in rows("stop_times.txt"):
            if r["trip_id"] in trips and r["arrival_time"]:
                times[r["trip_id"]][r["stop_id"]] = to_seconds(r["arrival_time"])
        calendar = list(rows("calendar.txt"))
        exceptions = list(rows("calendar_dates.txt"))
    # "XYZ-Weekday-00_036000_A..N55R" is indexed under "036000_A..N"
    index = defaultdict(list)
    for trip_id in trips:
        tail = "_".join(trip_id.split("_")[-2:])
        index[trip_key(tail)].append((trip_id, tail))
    return stops, trips, times, index, calendar, exceptions


def trip_key(tail):
    origin, _, path = tail.partition("_")
    route, _, rest = path.partition("..")
    return f"{origin}_{route}..{rest[:1]}"


def active_services(day):
    """Service ids running on day (YYYYMMDD)."""
    if day in _services:
        return _services[day]
    *_, calendar, exceptions = schedule()
    weekday = datetime.strptime(day, "%Y%m%d").strftime("%A").lower()
    active = {r["service_id"] for r in calendar
              if r["start_date"] <= day <= r["end_date"] and r[weekday] == "1"}
    for r in exceptions:
        if r["date"] == day:
            (active.add if r["exception_type"] == "1" else active.discard)(r["service_id"])
    _services[day] = active
    return active


def scheduled_arrival(rt_trip_id, day, stop_id):
    """Scheduled arrival as a Unix time, or None when no trip matches."""
    _, trips, times, index, *_ = schedule()
    # Live ids drop the prefix and sometimes the path suffix.
    matches = [(t, tail) for t, tail in index.get(trip_key(rt_trip_id), [])
               if trips[t] in active_services(day) and stop_id in times[t]]
    if not matches:
        return None
    exact = [m for m in matches if m[1].startswith(rt_trip_id)]
    trip_id = (exact or matches)[0][0]
    # GTFS times count from noon minus 12 hours, which handles clock changes.
    noon = datetime.strptime(day, "%Y%m%d").replace(hour=12, tzinfo=NY)
    return int(noon.timestamp()) - 12 * 3600 + times[trip_id][stop_id]


# ---------- live data ----------
_cache = {"at": 0.0, "rows": []}


def on_refresh(ok, *details):
    """Replaced by metrics.py, which records each refresh."""


def from_other_copy():
    """Replaced by dashboard.py. Rows from the copy of this server that is already fetching."""


def live_rows():
    """Upcoming stops for every train. Cached for 30 seconds."""
    rows = from_other_copy()
    if rows is not None:
        return rows
    with lock:
        return fetch_rows()


def fetch_rows():
    if time.time() - _cache["at"] < 30:
        return _cache["rows"]
    try:
        stops = schedule()[0]  # loaded first, so it isn't counted as feed time
        start = time.perf_counter()
        response = requests.get(FEED_URL, timeout=15)
        response.raise_for_status()
        size, shuttle = len(response.content), b""
        try:
            extra = requests.get(SHUTTLE_URL, timeout=8)
            extra.raise_for_status()
            shuttle, size = extra.content, size + len(extra.content)
        except requests.RequestException as error:  # the main lines still work without it
            log("Franklin shuttle feed skipped:", type(error).__name__)
        fetched = time.perf_counter()
        result = read_feed(response.content, stops)
        if shuttle and not any(r["route"] == "FS" for r in result):
            result += read_feed(shuttle, stops, {"FS"})
        save(result)
    except Exception:
        on_refresh(False)
        raise
    _cache.update(at=time.time(), rows=result)
    on_refresh(True, (fetched - start) * 1000, (time.perf_counter() - fetched) * 1000,
               size, result)
    return result


def read_feed(content, stops, only=None):
    """Turn the raw feed into one row per upcoming stop, with its delay."""
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(content)
    now, result = time.time(), []
    for entity in feed.entity:
        if not entity.HasField("trip_update"):
            continue
        trip = entity.trip_update.trip
        if only and trip.route_id not in only:
            continue
        day = (trip.start_date or datetime.now(NY).strftime("%Y%m%d")).replace("-", "")
        for update in entity.trip_update.stop_time_update:
            arrival = update.arrival.time or update.departure.time
            if arrival < now - 30:
                continue
            planned = scheduled_arrival(trip.trip_id, day, update.stop_id)
            result.append({
                "trip": trip.trip_id, "day": day, "route": trip.route_id,
                "stop_id": update.stop_id,
                "stop": stops.get(update.stop_id, update.stop_id),
                "direction": {"N": "north", "S": "south"}.get(update.stop_id[-1:], "?"),
                "arrival": arrival,
                "delay_min": None if planned is None else round((arrival - planned) / 60, 1),
            })
    return result


def next_stops(rows):
    """Each train's next stop only."""
    first = {}
    for r in rows:
        key = (r["trip"], r["day"])
        if key not in first or r["arrival"] < first[key]["arrival"]:
            first[key] = r
    return list(first.values())


# ---------- history ----------
def db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS delays(
        trip TEXT, day TEXT, route TEXT, stop_id TEXT, stop TEXT, hour INT, delay REAL,
        PRIMARY KEY(trip, day, stop_id))""")
    return con


def save(rows):
    """Keep the latest delay seen for each train at its next stop."""
    data = [(r["trip"], r["day"], r["route"], r["stop_id"], r["stop"],
             datetime.fromtimestamp(r["arrival"], NY).hour, r["delay_min"])
            for r in next_stops(rows) if r["delay_min"] is not None]
    con = db()
    with con:
        con.executemany("INSERT OR REPLACE INTO delays VALUES(?,?,?,?,?,?,?)", data)
    con.close()


def query(sql, args=()):
    con = db()
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def show(r):
    return {"route": r["route"], "stop": r["stop"], "direction": r["direction"],
            "arrives": datetime.fromtimestamp(r["arrival"], NY).strftime("%I:%M %p"),
            "minutes_away": max(0, round((r["arrival"] - time.time()) / 60)),
            "delay_min": r["delay_min"]}
