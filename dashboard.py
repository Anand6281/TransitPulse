"""Live delay dashboard and webhook alerts. server.py starts it."""
import asyncio
import json
import os
import socket
import threading
import time
from datetime import datetime
from urllib.parse import urlsplit

import requests
import uvicorn
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

import commute
import forecast
import metrics
import predictions
import theme
import transit
import trip
import version

PORT = int(os.environ.get("PORT", 8000))
# Set on a cloud host. Render fills in RENDER_EXTERNAL_URL by itself.
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
POLL_SECONDS = 31          # server.py caches the feed for 30 seconds
LATE, VERY_LATE = 3, 10    # minutes
MARGIN = 1                 # a delay must move this much before a new alert
FORGET_AFTER = 1800        # drop trains not seen for 30 minutes
HOOKS_FILE = transit.DATA / "webhooks.json"
COLLECT_FILE = transit.DATA / "collect_in_background"  # exists while the switch on /metrics is on
LABELS = {"on_time": "on time", "late": "late", "very_late": "very late"}

state = {"version": 0, "at": 0.0, "updated": None, "error": None, "trains": [], "events": []}
viewers = set()            # open delay boards
wake = threading.Event()   # set when someone opens one, or adds an alert
seen = {}                  # (trip, day) -> last alerted status, its delay, last seen


# ---------- status changes ----------
def status_of(delay):
    return "very_late" if delay >= VERY_LATE else "late" if delay >= LATE else "on_time"


def find_changes(trains, now, first_run):
    """Compare each train with its last alerted status and return the changes."""
    events = []
    for t in trains:
        if t["delay_min"] is None:
            continue
        key, delay, new = (t["trip"], t["day"]), t["delay_min"], status_of(t["delay_min"])
        old = seen.get(key)
        if old is None:
            # On startup, record the current state quietly. Later, a new train counts as on time.
            old = seen[key] = {"status": new if first_run else "on_time",
                               "delay": delay if first_run else 0.0}
        old["at"] = now
        if new != old["status"] and abs(delay - old["delay"]) >= MARGIN:
            events.append({
                "event": "delay_status_changed", "trip": t["trip"], "route": t["route"],
                "stop": t["stop"], "direction": t["direction"],
                "old_status": old["status"], "new_status": new, "delay_min": delay,
                "time": datetime.fromtimestamp(now, transit.NY).isoformat(timespec="seconds")})
            old.update(status=new, delay=delay)
    for key in [k for k, v in seen.items() if now - v["at"] > FORGET_AFTER]:
        del seen[key]
    return events


def poll_once(first_run=False):
    rows = transit.live_rows()
    trains = transit.next_stops(rows)
    try:
        forecast.observe(rows)
    except Exception as error:  # predictions are extra: never stop the board for them
        transit.log("Predictions skipped:", type(error).__name__, error)
    now = time.time()
    events = find_changes(trains, now, first_run)
    trains.sort(key=lambda t: (t["delay_min"] is None, -(t["delay_min"] or 0)))
    view = [{**transit.show(t), "id": f'{t["trip"]}|{t["day"]}',
             "status": "unknown" if t["delay_min"] is None else status_of(t["delay_min"])}
            for t in trains]
    state.update(version=state["version"] + 1, at=time.time(), error=None, trains=view,
                 updated=datetime.now(transit.NY).strftime("%I:%M:%S %p"),
                 events=(events[::-1] + state["events"])[:50])
    if events:
        threading.Thread(target=send_all, args=(events,), daemon=True).start()


def needed():
    """Work only while someone is watching, alerts are set up, or collecting is switched on."""
    return bool(viewers or load_hooks() or COLLECT_FILE.exists())


def poll_forever():
    first_run = True
    while True:
        wake.clear()
        if not needed():
            state["events"] = []
            seen.clear()
            first_run = True  # after a rest, don't report old changes as new
            wake.wait()
            continue
        try:
            poll_once(first_run)
            first_run = False
        except Exception as error:  # keep running through feed outages
            transit.log("Update failed, retrying:", error)
            state.update(version=state["version"] + 1, at=time.time(), error=str(error)[:200])
        time.sleep(POLL_SECONDS)


metrics.resting = lambda: not needed()


def start_polling():
    threading.Thread(target=poll_forever, daemon=True).start()


# ---------- webhooks ----------
def load_hooks():
    if PUBLIC_URL:  # visitors can't add webhooks; the owner sets them on the host
        return os.environ.get("WEBHOOK_URLS", "").split()
    return json.loads(HOOKS_FILE.read_text()) if HOOKS_FILE.exists() else []


def sentence(e):
    return (f'{e["route"]} train {e["direction"]}bound at {e["stop"]} is now '
            f'{LABELS[e["new_status"]]} ({e["delay_min"]:+g} min), was {LABELS[e["old_status"]]}')


def send(url, events):
    """Post events to one webhook. Discord and Slack get readable text, others get JSON."""
    host = urlsplit(url).hostname or ""
    lines = [sentence(e) for e in events[:12]]
    if len(events) > 12:
        lines.append(f"...and {len(events) - 12} more")
    if host in ("discord.com", "discordapp.com"):
        body = {"content": "\n".join(lines)[:1900]}
    elif host == "hooks.slack.com":
        body = {"text": "\n".join(lines)}
    else:
        body = {"events": events}
    try:
        return requests.post(url, json=body, timeout=10).ok
    except requests.RequestException:
        return False


def send_all(events):
    found = time.perf_counter()
    for url in load_hooks():
        ok = send(url, events)
        metrics.record("alerts", int(ok), (time.perf_counter() - found) * 1000)
        if not ok:
            transit.log("Webhook failed:", urlsplit(url).hostname)


# ---------- web pages ----------
def private(request):
    """True for this computer's own page. Webhook settings are never public."""
    origin, host = request.headers.get("origin"), request.headers.get("host", "")
    return (not PUBLIC_URL and host.rsplit(":", 1)[0] in ("localhost", "127.0.0.1")
            and (origin is None or urlsplit(origin).netloc == host))


async def home(request):
    page = PAGE
    if PUBLIC_URL:
        page = page[:page.index("<!--hooks-->")] + page[page.index("<!--/hooks-->"):]
    return HTMLResponse(page)


async def health(request):
    return JSONResponse({"app": "mta-transit", "updated": state["updated"]})


async def newest(request):
    """For the notice on the pages. The hosted copy is always the newest, so it never shows one."""
    return JSONResponse((None if PUBLIC_URL else version.newer()) or {})


async def collect(request):
    """The switch for collecting train history with no page open."""
    if not private(request):
        return JSONResponse({"error": "forbidden"}, 403)
    if request.method == "POST":
        if (await request.json()).get("on"):
            COLLECT_FILE.touch()
        else:
            COLLECT_FILE.unlink(missing_ok=True)
        wake.set()
    return JSONResponse({"on": COLLECT_FILE.exists()})


async def live(request):
    """The latest trains, for another copy of this server on the same computer."""
    if not private(request):
        return JSONResponse({"error": "forbidden"}, 403)
    return JSONResponse(await asyncio.to_thread(transit.live_rows))


async def events(request):
    """Server-sent events: push every update to the open page."""
    async def stream():
        me = object()
        viewers.add(me)
        wake.set()
        try:
            async for piece in updates():
                yield piece
        finally:
            viewers.discard(me)

    async def updates():
        # A page opened after a rest waits for fresh trains instead of showing old ones.
        old = time.time() - state["at"] > POLL_SECONDS * 2
        version, quiet = state["version"] if old else 0, 0
        while True:
            if state["version"] != version:
                version, quiet = state["version"], 0
                left = max(0, POLL_SECONDS - (time.time() - state["at"])) if state["at"] else 0
                yield f"data: {json.dumps({**state, 'next_in': left, 'every': POLL_SECONDS})}\n\n"
            elif quiet >= 15:
                quiet = 0
                yield ": still here\n\n"
            quiet += 1
            await asyncio.sleep(1)
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def list_hooks(request):
    if not private(request):
        return JSONResponse({"error": "forbidden"}, 403)
    return JSONResponse([urlsplit(u).hostname for u in load_hooks()])  # hides the secret part


async def edit_hooks(request):
    if not private(request):
        return JSONResponse({"error": "forbidden"}, 403)
    try:
        body, hooks, action = await request.json(), load_hooks(), request.path_params["action"]
        if action == "add":
            url = str(body["url"]).strip()
            if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
                return JSONResponse({"error": "Enter a full address starting with https://"}, 400)
            if url not in hooks:
                hooks.append(url)
        elif action == "remove":
            hooks.pop(int(body["index"]))
        elif action == "test":
            ok = await asyncio.to_thread(send, hooks[int(body["index"])], [{
                "event": "test", "trip": "test", "route": "A", "stop": "Test Station",
                "direction": "north", "old_status": "on_time", "new_status": "late",
                "delay_min": 5.0, "time": datetime.now(transit.NY).isoformat(timespec="seconds")}])
            return JSONResponse({"ok": ok})
        else:
            return JSONResponse({"error": "not found"}, 404)
    except (ValueError, KeyError, IndexError, TypeError):
        return JSONResponse({"error": "Bad request"}, 400)
    HOOKS_FILE.write_text(json.dumps(hooks, indent=2))
    wake.set()
    return JSONResponse({"ok": True})


routes = [Route("/", home), Route("/health", health), Route("/events", events),
          Route("/api/live", live), Route("/api/version", newest),
          Route("/api/collect", collect, methods=["GET", "POST"]),
          Route("/api/webhooks", list_hooks),
          Route("/api/webhooks/{action}", edit_hooks, methods=["POST"]), *metrics.routes, *predictions.routes, *commute.routes, *trip.routes]


def make_web(app, host, port):
    return uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning",
                                         access_log=False, timeout_graceful_shutdown=2))


_local = {"url": None}
_starting = threading.Lock()


local = requests.Session()
local.trust_env = False    # never send this computer's own traffic to a proxy


def other_copy(path, timeout):
    """Ask the copy of this server that holds the usual address. None if there isn't one."""
    try:
        reply = local.get(f"http://127.0.0.1:{PORT}{path}", timeout=timeout)
        return reply.json() if reply.ok else None
    except (requests.RequestException, ValueError):
        return None


def is_ours(reply):
    return isinstance(reply, dict) and reply.get("app") == "mta-transit"


def rows_from_other_copy():
    if PUBLIC_URL or _local["url"] or not is_ours(other_copy("/health", 2)):
        return None
    rows = other_copy("/api/live", 90)
    return rows if isinstance(rows, list) else None


def claim(port):
    """Take an address on this computer. None if something already has it."""
    sock = socket.socket()
    if os.name != "nt":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(100)
        return sock
    except OSError:
        sock.close()
        return None


def serve(sock):
    """Show the pages from this copy, and make it the only one that fetches trains."""
    web = make_web(Starlette(routes=routes), "127.0.0.1", PORT)
    threading.Thread(target=web.run, kwargs={"sockets": [sock]}, daemon=True).start()
    while not web.started:
        time.sleep(0.05)
    _local["url"] = f"http://localhost:{sock.getsockname()[1]}"
    metrics.remove_doubles()
    start_polling()


def stand_by():
    """Claude Desktop can start several copies. One takes the address; the rest only wait."""
    while not _local["url"]:
        with _starting:
            sock = None if _local["url"] else claim(PORT)
            if sock:
                serve(sock)
        time.sleep(20)


def start_local():
    """Start the dashboard on this computer if needed, and return its address."""
    with _starting:
        if _local["url"]:
            return _local["url"]
        if is_ours(other_copy("/health", 2)):
            return f"http://localhost:{PORT}"
        serve(claim(PORT) or claim(0))  # if another program has the port, use any free one
        return _local["url"]


transit.from_other_copy = rows_from_other_copy


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ACE delay board</title>
<style>/*theme*/
main{max-width:1160px;margin:auto;padding:20px 16px 48px}
.counts{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:0 0 22px}
.counts button{text-align:left;padding:12px 16px;border-color:transparent}
.counts button b{display:block;font-size:34px;line-height:1.1;font-weight:800;font-variant-numeric:tabular-nums}
.counts button[aria-pressed=true]{border-color:currentColor}
.cols{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:20px;align-items:start}
section{background:var(--card);border-radius:14px;padding:18px;margin-bottom:20px}
.bar{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}.bar input{flex:1;min-width:0}
.pager{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-top:14px;font-weight:650;font-variant-numeric:tabular-nums}
.pager button{min-width:110px}.pager button:disabled{opacity:.45;cursor:default;box-shadow:none;transform:none;border-color:var(--line)}
.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse}
th{text-align:left;color:var(--dim);font-size:14px;font-weight:600}
th,td{padding:8px 10px 8px 0;border-bottom:1px solid var(--line)}
td{font-variant-numeric:tabular-nums}td.stop{font-weight:650}td small{display:block;font-weight:400}
td .chip{white-space:nowrap}
ul{list-style:none;margin:0;padding:0}li{padding:11px 0;border-bottom:1px solid var(--line)}li:last-child{border:0}
#log{max-height:400px;overflow:auto}#log small{display:block;margin-top:2px}
#hooks li{display:flex;gap:8px;align-items:center}#hooks span{flex:1;min-width:0;overflow-wrap:anywhere}
@media(max-width:820px){.cols{grid-template-columns:minmax(0,1fr)}}
@media(max-width:560px){.counts{grid-template-columns:repeat(2,minmax(0,1fr))}td .chip{white-space:normal}}
</style></head><body><header class="platform"><div class="inside"><!--tabs--><h1>A, C and E train delays</h1>
<div class="said" id="live" role="status">Loading the schedule and live feed</div><!--train--></div><div class="edge"></div></header><main>
<div class="counts" id="counts"></div>
<div class="cols">
<section><h2>Trains and their next stop</h2>
<div class="bar"><input id="q" placeholder="Filter by station" aria-label="Filter by station">
<select id="route" aria-label="Route"><option value="">All routes</option><option>A</option><option>C</option>
<option>E</option><option value="H">Rockaway shuttle</option><option value="FS">Franklin shuttle</option></select></div>
<div class="scroll"><table><thead><tr><th>Route</th><th>Next stop</th><th>Arrives</th><th>Status</th></tr></thead>
<tbody id="rows"></tbody></table></div><div class="empty" id="none"></div><nav class="pager" id="pager" aria-label="Pages of trains" hidden><button type="button" id="prev">Previous</button><span id="where" role="status"></span><button type="button" id="nextpage">Next</button></nav></section>
<div>
<section><h2>Status changes</h2><ul id="log"></ul></section>
<!--hooks--><section><h2>Get alerts</h2><form class="bar" id="add"><input id="url" type="url" required placeholder="https://" aria-label="Webhook link">
<button class="main">Add</button></form><small id="msg" role="status">Paste a Discord or Slack webhook link. You get a message when a train becomes late, very late or on time again.</small><ul id="hooks"></ul></section><!--/hooks-->
</div></div></main>
<script>
const $=i=>document.getElementById(i),names={on_time:'On time',late:'Late',very_late:'Very late',unknown:'No schedule match'};
let data={trains:[],events:[]},only='',at=0,was=new Map();
const colors={A:'2850AD',C:'2850AD',E:'2850AD',H:'6E7278',FS:'6E7278'},shown={H:'S',FS:'S'};
const el=(t,text,c)=>{const e=document.createElement(t);if(text!=null)e.textContent=text;if(c)e.className=c;return e};
function draw(){
  const q=$('q').value.trim().toLowerCase(),r=$('route').value;
  const match=t=>(!r||t.route==r)&&t.stop.toLowerCase().includes(q);
  const list=data.trains.filter(match),events=data.events.filter(match);
  $('counts').replaceChildren(...Object.keys(names).map(k=>{const d=el('button',null,k);d.type='button';d.setAttribute('aria-pressed',only==k);d.title='Show only these trains';
    d.append(el('b',list.filter(t=>t.status==k).length),names[k]);d.onclick=()=>{only=only==k?'':k;at=0;draw();$('counts').children[Object.keys(names).indexOf(k)].focus()};return d}));
  const seen=list.filter(t=>!only||t.status==only),pages=Math.max(1,Math.ceil(seen.length/10));at=Math.min(at,pages-1);
  $('rows').replaceChildren(...seen.slice(at*10,at*10+10).map(t=>{const tr=el('tr');
    const stop=el('td',t.stop,'stop');stop.append(el('small',t.direction+'bound'));
    const late=t.status=='late'||t.status=='very_late';
    const line=el('td'),state=el('td'),chip=el('span',names[t.status]+(late?', '+t.delay_min+' min':''),'chip '+t.status);
    if(was.has(t.id)&&was.get(t.id)!=t.status)chip.classList.add('changed');
    line.append(paint(el('span',shown[t.route]||t.route,'tile'),colors[t.route]));state.append(chip);
    tr.append(line,stop,el('td',t.arrives),state);return tr}));
  $('pager').hidden=pages<2;$('where').textContent='Page '+(at+1)+' of '+pages;$('prev').disabled=!at;$('nextpage').disabled=at==pages-1;
  $('none').textContent=data.updated&&!seen.length?'No trains match.':'';
  $('log').replaceChildren(...(events.length?events.map(e=>{const li=el('li');
    li.append(el('span',names[e.new_status],'chip '+e.new_status),` ${e.route} train at ${e.stop}, ${e.delay_min} min. `,
      el('small',`Was ${names[e.old_status].toLowerCase()}, ${e.time.slice(11,16)}`));return li})
    :[el('li','No changes yet. New ones appear here.','empty')]));
}
$('prev').onclick=()=>{at--;draw()};$('nextpage').onclick=()=>{at++;draw()};
const params=new URLSearchParams(location.search);
$('q').value=params.get('station')||'';$('route').value=params.get('route')||'';
if($('route').selectedIndex<0)$('route').value='';
$('q').oninput=$('route').onchange=()=>{at=0;const p=new URLSearchParams();  // keep the link shareable
  if($('q').value.trim())p.set('station',$('q').value.trim());if($('route').value)p.set('route',$('route').value);
  history.replaceState(null,'','/'+(p.size?'?'+p:''));draw()};
/*train*/let es,away;
function connect(){es=new EventSource('/events');
es.onmessage=m=>{was=new Map(data.trains.map(t=>[t.id,t.status]));data=JSON.parse(m.data);$('next').hidden=false;wait(data.next_in,data.every);$('live').className='said'+(data.error?' err':'');
  $('live').textContent=data.error?'Update failed, retrying: '+data.error:'Live, updated '+data.updated;draw()};
es.onerror=()=>{$('next').hidden=true;$('live').className='said err';$('live').textContent='Disconnected, reconnecting'};
}
connect();
document.addEventListener('visibilitychange',()=>{clearTimeout(away);  // a forgotten tab stops after 5 minutes
  if(document.hidden)away=setTimeout(()=>{es.close();$('next').hidden=true;$('live').textContent='Paused while this tab was in the background'},300000);
  else if(es.readyState==2)connect()});
const post=(p,b)=>fetch('/api/webhooks/'+p,{method:'POST',body:JSON.stringify(b)}).then(r=>r.json());
async function hooks(){const list=await(await fetch('/api/webhooks')).json();
  $('hooks').replaceChildren(...list.map((h,index)=>{const li=el('li'),t=el('button','Test'),x=el('button','Remove');
    t.onclick=async()=>{$('msg').textContent='Sending test';$('msg').textContent=(await post('test',{index})).ok?'Test delivered.':'Test failed. Check the address.'};
    x.onclick=async()=>{await post('remove',{index});$('msg').textContent='Webhook removed.';hooks()};
    li.append(el('span',h),t,x);return li}))}
if($('add'))$('add').onsubmit=async e=>{e.preventDefault();const r=await post('add',{url:$('url').value});
  $('msg').textContent=r.error||'Webhook added.';if(r.ok)$('url').value='';hooks()};
draw();if($('add'))hooks();
</script></body></html>"""
PAGE = theme.finish(PAGE, "/")
