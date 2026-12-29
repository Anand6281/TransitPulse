"""Plans a trip between two stops, with transfers, using live train times where they exist.

It scans every departure in time order (the "connection scan" method), keeping the earliest
arrival at each station for one, two and three rides. Live delays are applied before the scan,
so a late train can change which route wins.
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import feeds
import transit

LOOK_AHEAD = 3 * 3600
MAX_RIDES = 3
CHANGE = 120                # seconds to change trains inside one station
NEW_YORK = "ny-ace"         # its timetable covers the whole subway
SUBWAY_FEEDS = ("gtfs-ace", "gtfs-bdfm", "gtfs-g", "gtfs-jz", "gtfs-nqrw", "gtfs-l", "gtfs", "gtfs-si")


# ---------- live data ----------
def subway_live(con, days):
    """Live updates for every subway line, keyed by timetable trip id. Also counts feeds that failed."""
    def fetch(name):
        try:
            return feeds.live_updates({"rt": transit.FEED_URL.replace("gtfs-ace", name)}, "")
        except feeds.FeedError:
            return None
    with ThreadPoolExecutor(len(SUBWAY_FEEDS)) as pool:
        found = list(pool.map(fetch, SUBWAY_FEEDS))
    index = {}
    for day in days:
        for (trip,) in con.execute("SELECT id FROM trips JOIN running r USING(service) WHERE r.day = ?", (day,)):
            tail = "_".join(trip.split("_")[-2:])
            index.setdefault((day, transit.trip_key(tail)), []).append((trip, tail))
    live = {}
    for group in filter(None, found):
        for short, updates in group.items():
            for update in updates:
                options = index.get((update["day"], transit.trip_key(short)), [])
                exact = [o for o in options if o[1].startswith(short)]
                name = (exact or options or [(short,)])[0][0]
                live.setdefault(name, []).append(update)
    return live, sum(f is None for f in found)


def apply_live(stops, update, base, now):
    """Move a trip's stop times to where the live feed says they will be."""
    order = {stop: seq for seq, stop, _ in reversed(stops)}
    known = {}
    for u in update["stops"]:
        seq = u["seq"] if u["seq"] is not None and any(s[0] == u["seq"] and s[1] == u["stop"] for s in stops) \
            else order.get(u["stop"])
        if seq is not None:
            known[seq] = u
    first, delay, result = min(known, default=None), update["delay"], []
    for seq, stop, at in stops:
        u = known.get(seq)
        due = base + at
        if u and u["time"]:
            delay = u["time"] - due
        elif u and u["delay"] is not None:
            delay = u["delay"]
        elif first is not None and seq < first and due < now:
            continue  # the train has already left this stop
        if u and u["skipped"]:
            continue
        result.append((stop, due + (delay or 0), None if delay is None else delay))
    return result


def load_trips(con, live, now, start):
    """Every trip running in the next few hours: (line, toward, live?, [(station, time, delay)])."""
    zone = ZoneInfo(con.execute("SELECT zone FROM info").fetchone()[0])
    station = dict(con.execute("SELECT id, station FROM stops").fetchall())
    names = dict(con.execute("SELECT id, route FROM names").fetchall())
    trips, scheduled = [], set()

    def add(line, toward, is_live, stops):
        stops = [(station[s], at, delay) for s, at, delay in stops if s in station]
        for i in range(1, len(stops)):  # live predictions can jitter: a train never arrives before it left
            if stops[i][1] < stops[i - 1][1]:
                stops[i] = (stops[i][0], stops[i - 1][1], stops[i][2])
        if len(stops) > 1 and stops[-1][1] > start:
            trips.append((line, toward, is_live, stops))

    for back in (1, 0, -1):
        date = datetime.fromtimestamp(start, zone) - timedelta(days=back)
        base = int(date.replace(hour=12, minute=0, second=0, microsecond=0).timestamp()) - 43200
        day, current, stops = date.strftime("%Y%m%d"), None, []

        def finish():
            if not current:
                return
            update = next((u for u in live.get(current[1], ()) if u["day"] in ("", day)), None)
            if update and update["canceled"]:
                return
            times = apply_live(stops, update, base, now) if update else [(s, base + at, None) for _, s, at in stops]
            add(current[2], current[3], update is not None, times)
        for r in con.execute("""SELECT p.n, p.id, p.route, p.toward, t.seq, t.stop, t.at
                FROM trips p JOIN running r ON r.service = p.service AND r.day = ? JOIN times t ON t.trip = p.n
                WHERE t.at BETWEEN ? AND ? ORDER BY p.n, t.seq""",
                (day, start - base - 5400, start - base + LOOK_AHEAD)):
            if not current or r[0] != current[0]:
                finish()
                current, stops = r[:4], []
                scheduled.add(r[1])
            stops.append((r[4], r[5], r[6]))
        finish()
    for trip, updates in live.items():  # extra trains that aren't in the timetable
        if trip in scheduled or con.execute("SELECT 1 FROM trips WHERE id = ?", (trip,)).fetchone():
            continue
        for u in updates:
            stops = [(s["stop"], s["time"], None) for s in u["stops"] if s["time"] and not s["skipped"]]
            if stops and not u["canceled"]:
                end = con.execute("SELECT name FROM stops WHERE id = ?", (stops[-1][0],)).fetchone()
                add(names.get(u["route"], u["route"]), end[0] if end else "", True, stops)
    return trips, zone


# ---------- the search ----------
def connections(trips):
    """Every hop from one stop to the next, in order of departure."""
    hops = [(stops[i][1], stops[i + 1][1], n, i) for n, (_, _, _, stops) in enumerate(trips)
            for i in range(len(stops) - 1)]
    hops.sort()
    return hops


def scan(trips, hops, walks, origin, goal, start):
    """Earliest arrival at the goal for each number of rides."""
    far = float("inf")
    ready = [{origin: start}] + [{} for _ in range(MAX_RIDES)]   # when you can board there
    came = [{} for _ in range(MAX_RIDES + 1)]                    # the ride, and any walk after it
    landed = [{} for _ in range(MAX_RIDES + 1)]                  # earliest arrival by train
    boarded = [{} for _ in range(MAX_RIDES + 1)]
    best = [far] * (MAX_RIDES + 1)
    for other, seconds in walks.get(origin, {}).items():
        if other != origin:
            ready[0][other] = start + seconds
            came[0][other] = (None, origin)
    for leaves, arrives, n, i in hops:
        if leaves < start:
            continue
        if leaves > min(best):
            break
        here, there = trips[n][3][i][0], trips[n][3][i + 1][0]
        for k in range(1, MAX_RIDES + 1):
            if n not in boarded[k]:
                if ready[k - 1].get(here, far) > leaves:
                    continue
                boarded[k][n] = i
            if arrives >= landed[k].get(there, far):
                continue
            landed[k][there] = arrives
            ride = ("ride", n, boarded[k][n], i + 1)
            if there == goal:
                if arrives < best[k]:
                    best[k] = arrives
                    came[k][goal] = (ride, None)
                continue
            exits = walks.get(there, {})
            for other, seconds in ((there, exits.get(there, CHANGE)), *exits.items()):
                when, walk = arrives + seconds, None if other == there else there
                if other == goal and when < best[k]:
                    best[k] = when
                    came[k][goal] = (ride, walk)
                elif other != goal and when < ready[k].get(other, far):
                    ready[k][other] = when
                    came[k][other] = (ride, walk)
    return best, came


def trace(trips, came, rides, origin, goal):
    """Follow the search back from the goal to the start."""
    legs, place = [], goal
    for k in range(rides, -1, -1):
        if k == 0 and place == origin:
            break
        if place not in came[k]:
            return None
        ride, walked_from = came[k][place]
        if walked_from is not None:
            legs.append(("walk", walked_from, place))
        if ride:
            legs.append(ride)
            place = trips[ride[1]][3][ride[2]][0]
    return legs[::-1]


def leave_later(trips, legs, walks, start):
    """Swap earlier rides for later ones that still connect, so waits are shorter."""
    for x in range(len(legs) - 2, -1, -1):
        if legs[x][0] == "walk":
            continue
        _, n, a, b = legs[x]
        here, there = trips[n][3][a][0], trips[n][3][b][0]
        y, gap = x + 1, walks.get(there, {}).get(there, CHANGE)
        if legs[y][0] == "walk":
            gap, y = walks[there][legs[y][2]], y + 1
        if y >= len(legs):
            continue
        limit = trips[legs[y][1]][3][legs[y][2]][1] - gap
        latest = trips[n][3][a][1]
        for m, (_, _, _, stops) in enumerate(trips):
            for i, (s, at, _) in enumerate(stops):
                if s == here and at > latest:
                    j = next((j for j in range(i + 1, len(stops)) if stops[j][0] == there), None)
                    if j is not None and stops[j][1] <= limit:
                        latest, legs[x] = at, ("ride", m, i, j)
                    break
    return legs


# ---------- what the tool returns ----------
def pick(con, text, walks):
    """Find one station by name or id. Returns (id, name) or a list to choose from."""
    rows = con.execute("SELECT id, name, routes FROM stations").fetchall()
    exact = [r for r in rows if r["id"] == text.strip()]
    if not exact:
        def words(s):
            return re.findall(r"[a-z0-9]+", re.sub(r"\bstreet\b", "st", re.sub(r"\bavenue\b", "av", s.lower())))
        want = words(text)
        exact = [r for r in rows if words(r["name"] or "") == want] or \
                [r for r in rows if want and all(w in words(r["name"] or "") for w in want)]
    apart = []
    for r in exact:  # stations joined by a passage count as one
        if not any(r["id"] in walks.get(a["id"], {}) for a in apart):
            apart.append(r)
    return apart


def leaving_time(text, now, zone):
    if not text.strip():
        return now
    today = datetime.fromtimestamp(now, zone)
    for form in ("%H:%M", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p"):
        try:
            t = datetime.strptime(text.strip().upper(), form)
        except ValueError:
            continue
        at = today.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if at.timestamp() < now - 120:
            at += timedelta(days=1)
        return int(at.timestamp())
    raise feeds.FeedError("Give the leaving time like 5:30 PM.")


def plan(spec, start_text, goal_text, leave_at=""):
    feed, key = feeds.resolve(spec)
    now = int(time.time())
    with feeds.open_schedule(feed["schedule"]) as con:
        zone = ZoneInfo(con.execute("SELECT zone FROM info").fetchone()[0])
        start = leaving_time(leave_at, now, zone)
        walks = {}
        for a, b, seconds in con.execute("SELECT a, b, seconds FROM walks"):
            walks.setdefault(a, {})[b] = seconds
        ends = []
        for which, text in (("from", start_text), ("to", goal_text)):
            found = pick(con, text, walks)
            if len(found) != 1:
                return {"status": "choose_stop" if found else "error", "which": which,
                        "stops": [{"id": r["id"], "name": r["name"], "routes": r["routes"]} for r in found[:15]],
                        "message": f"Several stops match '{text}'. Ask which one, then call again with its id."
                        if found else f"No stop matches '{text}'."}
            ends.append(found[0])
        origin, goal = ends
        if origin["id"] == goal["id"] or goal["id"] in walks.get(origin["id"], {}):
            return {"status": "error", "message": "Those are the same station, or a short walk apart."}
        missing = 0
        if feed["id"] == NEW_YORK:
            days = [(datetime.fromtimestamp(now, zone) - timedelta(days=d)).strftime("%Y%m%d") for d in (1, 0)]
            live, missing = subway_live(con, days)
        else:
            live = feeds.live_updates(feed, key)
        trips, _ = load_trips(con, live, now, start)
        names = dict(con.execute("SELECT id, name FROM stations").fetchall())
        colors = dict(con.execute("SELECT route, color FROM colors").fetchall())
    # Any part of the same station will do to start or finish, so those walks are free.
    for a, others in walks.items():
        for b in others:
            if a != b and names.get(a) == names.get(b) and (a == origin["id"] or b == goal["id"]):
                others[b] = 0
    hops, options, seen, leave = connections(trips), [], set(), start
    for _ in range(3):
        best, came = scan(trips, hops, walks, origin["id"], goal["id"], leave)
        reached, quickest, first = [], float("inf"), None
        for k in range(1, MAX_RIDES + 1):
            if best[k] < quickest - (240 if reached else 0):  # another change must save 4 minutes
                quickest = best[k]
                legs = trace(trips, came, k, origin["id"], goal["id"])
                if legs:
                    reached.append(leave_later(trips, legs, walks, leave))
        for legs in reached:
            rides = [x for x in legs if x[0] == "ride"]
            mark = tuple(x[1:] for x in rides)
            boards = trips[rides[0][1]][3][rides[0][2]][1]
            first = min(first or boards, boards)
            if mark not in seen:
                seen.add(mark)
                options.append(describe(trips, legs, walks, names, zone, now, colors))
        if first is None:
            break
        leave = first + 1
    options.sort(key=lambda o: (o["_end"], -o["_start"]))
    keep = []
    for o in options:  # drop any that leave earlier and arrive no sooner than another with as few changes
        if not any(p["_start"] >= o["_start"] and p["_end"] <= o["_end"] and p["changes"] <= o["changes"]
                   for p in options if p is not o and (p["_start"], p["_end"]) != (o["_start"], o["_end"])):
            keep.append(o)
    for o in options:
        o.pop("_start"), o.pop("_end")
    if not keep:
        return {"status": "error", "message": "No route found with up to two changes in the next 3 hours."}
    result = {"status": "ok", "agency": feed["name"] if feed["id"] != NEW_YORK else "New York subway",
              "from": origin["name"], "to": goal["name"], "from_id": origin["id"], "to_id": goal["id"],
              "as_of": datetime.fromtimestamp(now, zone).strftime("%I:%M %p").lstrip("0"), "options": keep[:3]}
    if missing:
        result["note"] = f"{missing} of {len(SUBWAY_FEEDS)} live feeds didn't answer, so some times are from the timetable."
    return result


def describe(trips, legs, walks, names, zone, now, colors):
    def clock(t):
        return datetime.fromtimestamp(t, zone).strftime("%I:%M %p").lstrip("0")
    steps, end, begin, lead = [], None, None, 0
    for leg in legs:
        if leg[0] == "walk":
            seconds, a, b = walks[leg[1]][leg[2]], names.get(leg[1], leg[1]), names.get(leg[2], leg[2])
            if seconds:
                steps.append({"walk": f"Change platforms at {a}" if a == b else f"{a} to {b}",
                              "minutes": max(1, round(seconds / 60))})
            if end is None:
                lead = seconds
            else:
                end += seconds
            continue
        _, n, a, b = leg
        line, toward, is_live, stops = trips[n]
        board, off = stops[a], stops[b]
        if begin is None:
            begin = board[1] - lead
        end = off[1]
        delay = board[2]
        steps.append({"take": line, "color": colors.get(line, ""), "toward": toward, "from": names.get(board[0], board[0]),
                      "leaves": clock(board[1]), "to": names.get(off[0], off[0]), "arrives": clock(off[1]),
                      "stops": b - a, "status": "timetable only" if not is_live else
                      "live" if delay is None else "live, on time" if abs(delay) < 90 else
                      f"live, {abs(round(delay / 60))} min {'late' if delay > 0 else 'early'}"})
    rides = sum("take" in s for s in steps)
    return {"leave": clock(begin), "arrive": clock(end), "minutes": round((end - begin) / 60),
            "leaves_in_minutes": max(0, int((begin - now) // 60)), "changes": rides - 1, "steps": steps,
            "_start": begin, "_end": end}
