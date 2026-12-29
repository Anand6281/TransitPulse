"""MTA Transit MCP Server.

  python server.py         for an app on this computer, such as Claude Desktop
  python server.py --web   for the cloud: MCP at /mcp, live dashboard at /, metrics at /metrics
"""
import functools
import os
import sys
import threading
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode, urlsplit

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

import dashboard
import feeds
import planner
import remember
import transit
import version
from metrics import measured

def with_notice(tool):
    """Add a note to a tool's answer when the user runs an older version."""
    @functools.wraps(tool)
    def run(*args, **kwargs):
        result = tool(*args, **kwargs)
        update = None if dashboard.PUBLIC_URL else version.newer()
        if update and isinstance(result, dict):
            result = {**result, "update_available": f"Tell the user: version {update['latest']} is out, "
                      f"and they run {update['yours']}. Download it from {update['url']}"}
        return result
    return run


READ_ONLY = ToolAnnotations(read_only_hint=True)
mcp = MCPServer("mta-transit", version=version.VERSION, instructions=(
    "Live transit data. The delay tools and open_dashboard cover the New York A, C, E and "
    "shuttle lines: when the user first sets this up, or asks for a dashboard, give them the "
    "link from open_dashboard. For a commute, or any other US city, use open_commute or "
    "next_arrivals. To get from one stop to another, use plan_trip. When the user pastes a transit link, with or without a key, use add_feed."))


# ---------- tools ----------
@mcp.tool(annotations=READ_ONLY)
@measured
@with_notice
def live_arrivals(station: str, route: str = "", limit: int = 10) -> list[dict]:
    """Next trains at a station (part of the name is fine), optionally for one route."""
    rows = [r for r in transit.live_rows() if station.lower() in r["stop"].lower()
            and (not route or r["route"] == route.upper())]
    return [transit.show(r) for r in sorted(rows, key=lambda r: r["arrival"])[:limit]]


@mcp.tool(annotations=READ_ONLY)
@measured
@with_notice
def late_trains(min_delay: float = 5, route: str = "") -> list[dict]:
    """Trains now running at least min_delay minutes late, worst first."""
    rows = [r for r in transit.next_stops(transit.live_rows())
            if r["delay_min"] is not None and r["delay_min"] >= min_delay
            and (not route or r["route"] == route.upper())]
    return [transit.show(r) for r in sorted(rows, key=lambda r: -r["delay_min"])]


@mcp.tool(annotations=READ_ONLY)
@measured
@with_notice
def worst_stops(days: int = 7, min_trains: int = 5, limit: int = 10) -> list[dict]:
    """Stops with the highest average delay in the history this server has collected."""
    transit.live_rows()
    since = (datetime.now(transit.NY) - timedelta(days=days)).strftime("%Y%m%d")
    found = transit.query("""SELECT stop, stop_id, ROUND(AVG(delay), 1), COUNT(*) FROM delays
                     WHERE day >= ? GROUP BY stop_id HAVING COUNT(*) >= ?
                     ORDER BY AVG(delay) DESC LIMIT ?""", (since, min_trains, limit))
    return [{"stop": s, "stop_id": i, "avg_delay_min": d, "trains_seen": n}
            for s, i, d, n in found]


@mcp.tool(annotations=READ_ONLY)
@measured
@with_notice
def predict_delay(station: str, route: str, hour: int) -> dict:
    """Expected delay for a route at a station and hour (0-23), from collected history."""
    transit.live_rows()
    route = route.upper()
    exact = "route = ? AND hour = ? AND instr(lower(stop), lower(?)) > 0"
    for basis, where, args in (
        ("this station and hour", exact, (route, hour, station)),
        ("this route and hour", "route = ? AND hour = ?", (route, hour)),
        ("this route, all hours", "route = ?", (route,)),
    ):
        avg, n = transit.query(f"SELECT AVG(delay), COUNT(*) FROM delays WHERE {where}", args)[0]
        if n >= 5:
            return {"predicted_delay_min": round(avg, 1), "based_on": basis, "trains_seen": n}
    return {"predicted_delay_min": None, "note": "Not enough history yet. It builds up while the server runs."}


@mcp.tool(annotations=READ_ONLY)
@measured
@with_notice
def open_dashboard(station: str = "", route: str = "") -> dict:
    """Create a link to a live web dashboard of train delays that updates by itself.

    Optionally filter it to a station (part of the name is fine) and a route
    (A, C, E, H for the Rockaway shuttle, FS for the Franklin shuttle).
    Always show the user the full link.
    """
    route = route.strip().upper()
    if route and route not in transit.ROUTES:
        return {"error": f"Route must be one of {', '.join(sorted(transit.ROUTES))}."}
    filters = {k: v for k, v in (("station", station.strip()), ("route", route)) if v}
    base = dashboard.PUBLIC_URL or dashboard.start_local()
    note = ("Anyone with this link can open it." if dashboard.PUBLIC_URL else
            "This link works only on this computer, while this app is open.")
    return {"url": f"{base}/" + (f"?{urlencode(filters)}" if filters else ""), "note": note}


@mcp.tool(annotations=READ_ONLY)
@measured
@with_notice
def open_commute(place: str = "", realtime_url: str = "", schedule_url: str = "") -> dict:
    """Create a link to live arrivals for any US city, or for a transit link the user pastes.

    Give a city, state or agency name in place, or the agency's GTFS Realtime trip updates
    link in realtime_url (and its GTFS zip in schedule_url if known). The user picks their stop
    on the page, and the page asks for a key if one is needed. If the user pasted a link and
    key in chat, call add_feed instead. Never put a key in a link.
    Always show the user the full link.
    """
    base = f"{dashboard.PUBLIC_URL or dashboard.start_local()}/commute"
    if realtime_url:
        links = {"rt": feeds.without_key(realtime_url), "schedule": schedule_url}
        return {"url": f"{base}#{urlencode({k: v for k, v in links.items() if v})}"}
    if not place:
        return {"url": base}
    places, complete = feeds.find_places(place)
    if not places:
        return {"url": base, "note": "No match by that name. The user can search or paste a link there."
                if complete else "The full city list is unavailable right now."}
    return {"matches": [{"feed_id": p["id"], "agency": p["name"], "place": p["place"], "needs_free_key": p["needs_key"],
                         "url": f"{base}#{urlencode({'id': p['id']})}"} for p in places[:8]]}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
@measured
@with_notice
def add_feed(realtime_url: str, key: str = "", schedule_url: str = "", name: str = "",
             place: str = "", key_name: str = "", key_in: str = "link") -> dict:
    """Add a transit agency from a GTFS Realtime trip updates link the user pasted, with its key.

    schedule_url is the agency's GTFS zip. It is needed only if the link isn't in the city list.
    key_name and key_in ("link" or "header") say how the agency takes its key; known agencies
    fill these in themselves. Never repeat the key back to the user.
    """
    spec = {"rt": realtime_url, "key": key, "schedule": schedule_url, "key_in": key_in,
            "key_name": key_name or "api_key"}
    try:
        result = feeds.check(spec) if dashboard.PUBLIC_URL else feeds.save_feed(spec, name, place)
    except feeds.FeedError as error:
        return {"status": error.status, "message": str(error)}
    result.pop("key", None)
    result.pop("custom", None)
    if result["status"] not in ("ok", "loading"):
        return result
    base = f"{dashboard.PUBLIC_URL or dashboard.start_local()}/commute"
    if dashboard.PUBLIC_URL:  # shared server without logins, so nobody's key is kept
        links = {"rt": feeds.without_key(realtime_url), "schedule": schedule_url}
        return {**result, "url": f"{base}#{urlencode({k: v for k, v in links.items() if v})}",
                "note": "The feed works. This shared server doesn't keep keys: pass realtime_url, key "
                        "and schedule_url to next_arrivals each time. The page asks for the key once."}
    return {**result, "feed_id": result["id"], "url": f"{base}#{urlencode({'id': result['id']})}",
            "note": "Saved on this computer. It is now in the page's drop-down, and next_arrivals "
                    "works with this feed_id."}


@mcp.tool(annotations=READ_ONLY)
@measured
@with_notice
def next_arrivals(stop: str, feed_id: str = "", place: str = "", realtime_url: str = "",
                  key: str = "", schedule_url: str = "", key_name: str = "",
                  key_in: str = "link") -> dict:
    """Next live arrivals at a stop, for any US agency.

    Say which agency with feed_id (from open_commute or add_feed), or a city or agency name in
    place, or a pasted realtime_url with its key. stop is part of the stop's name, or a stop id.
    """
    try:
        if not feed_id and not realtime_url:
            places, _ = feeds.find_places(place)
            if len(places) != 1:
                return {"status": "choose_agency" if places else "error", "matches": places[:10],
                        "message": "Pick one feed_id." if places else "No agency found by that name."}
            feed_id = places[0]["id"]
        spec = {"id": feed_id, "rt": realtime_url, "key": key, "schedule": schedule_url,
                "key_in": key_in, "key_name": key_name or "api_key"}
        found = feeds.find_stops(spec, stop)
        same = [s for s in found if s["name"].lower() == stop.strip().lower()]
        chosen = same if len(same) == 1 else found
        if len(chosen) > 1:
            return {"status": "choose_stop", "stops": chosen,
                    "message": "Pick a stop and call again with its id as stop."}
        if chosen:
            stop, title = chosen[0]["id"], chosen[0]["name"]
        else:
            title = stop  # it may already be a stop id
        result = feeds.arrivals(spec, stop)
        return {"status": "ok", "stop": title, "updated": result["updated"],
                "arrivals": result["arrivals"][:12]}
    except feeds.FeedError as error:
        return {"status": error.status, "message": str(error)}


@mcp.tool(annotations=READ_ONLY)
@measured
@with_notice
def plan_trip(start: str, destination: str, place: str = "New York", leave_at: str = "",
              feed_id: str = "", realtime_url: str = "", key: str = "", schedule_url: str = "",
              key_name: str = "", key_in: str = "link") -> dict:
    """Plan a trip between two stops with live times: which train to take, where to change, when you arrive.

    start and destination are stop names (part is fine) or stop ids. place is a city or agency; New York
    covers the whole subway. leave_at is optional, like "5:30 PM"; empty means now. Works within one
    agency, with up to two changes. If several stops match, ask the user which one.
    Give the user the live_page link too: it keeps the trip up to date.
    """
    try:
        if not feed_id and not realtime_url:
            if place.strip().lower() in ("", "new york", "nyc", "new york city", "new york subway", "mta"):
                feed_id = planner.NEW_YORK
            else:
                places, _ = feeds.find_places(place)
                if len(places) != 1:
                    return {"status": "choose_agency" if places else "error", "matches": places[:10],
                            "message": "Pick one feed_id." if places else "No agency found by that name."}
                feed_id = places[0]["id"]
        result = planner.plan({"id": feed_id, "rt": realtime_url, "key": key, "schedule": schedule_url,
                               "key_in": key_in, "key_name": key_name or "api_key"}, start, destination, leave_at)
        if result["status"] == "ok" and feed_id:
            link = {"id": feed_id, "from": result["from_id"], "to": result["to_id"], "a": result["from"], "b": result["to"]}
            result["live_page"] = f"{dashboard.PUBLIC_URL or dashboard.start_local()}/trip#{urlencode(link, quote_via=quote)}"
        return result
    except feeds.FeedError as error:
        return {"status": error.status, "message": str(error)}


def web_app():
    """MCP endpoint and dashboard in one web app."""
    security = None  # the SDK's localhost-only rules
    if dashboard.PUBLIC_URL:
        security = TransportSecuritySettings(
            allowed_hosts=[urlsplit(dashboard.PUBLIC_URL).netloc],
            allowed_origins=[dashboard.PUBLIC_URL])
    app = mcp.streamable_http_app(stateless_http=True, transport_security=security)
    app.router.routes.extend(dashboard.routes)
    return app


if __name__ == "__main__":
    if "--web" in sys.argv:
        remember.start()
        dashboard.start_polling()
        host = "0.0.0.0" if dashboard.PUBLIC_URL else "127.0.0.1"
        transit.log("Dashboard:", dashboard.PUBLIC_URL or f"http://localhost:{dashboard.PORT}")
        dashboard.make_web(web_app(), host, dashboard.PORT).run()
    else:
        threading.Thread(target=dashboard.stand_by, daemon=True).start()
        mcp.run()
