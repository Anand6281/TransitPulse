"""Measures the server while it runs, and shows the numbers at /metrics."""
import functools
import sqlite3
import time
from contextlib import closing
from statistics import median

from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

import theme
import transit

METRICS_DB = transit.DATA / "metrics.db"
KEEP_DAYS = 30
STARTED = time.time()
_last_refresh = {"at": None}


def resting():
    """Replaced by dashboard.py. True while nobody is watching and no alerts are set up."""
    return False


def connect():
    con = sqlite3.connect(METRICS_DB, timeout=10)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS refreshes(at REAL, ok INT, gap REAL, fetch_ms REAL,
            process_ms REAL, bytes INT, trains INT, stop_times INT, matched INT);
        CREATE TABLE IF NOT EXISTS tool_calls(at REAL, ok INT, tool TEXT, ms REAL);
        CREATE TABLE IF NOT EXISTS alerts(at REAL, ok INT, ms REAL);
        CREATE INDEX IF NOT EXISTS refreshes_at ON refreshes(at);""")
    return con


def remove_doubles():
    """Once: drop refreshes that a second copy of the server saved within the same half minute."""
    try:
        with closing(connect()) as con:
            con.isolation_level = None
            con.execute("BEGIN IMMEDIATE")
            if con.execute("PRAGMA user_version").fetchone()[0] == 0:
                kept, extra = 0, []
                for row, at in con.execute("SELECT rowid, at FROM refreshes ORDER BY at").fetchall():
                    if at - kept < 15:
                        extra.append((row,))
                    else:
                        kept = at
                con.executemany("DELETE FROM refreshes WHERE rowid = ?", extra)
                con.execute("PRAGMA user_version = 1")
            con.execute("COMMIT")
    except sqlite3.Error as error:
        transit.log("Metrics not cleaned:", error)


def record(table, *values):
    """Save one measurement. A problem here must never stop the server."""
    try:
        with closing(connect()) as con, con:
            con.execute(f"INSERT INTO {table} VALUES({','.join('?' * (len(values) + 1))})",
                        (time.time(), *values))
            con.execute(f"DELETE FROM {table} WHERE at < ?", (time.time() - KEEP_DAYS * 86400,))
    except sqlite3.Error as error:
        transit.log("Metric not saved:", error)


def record_refresh(ok, fetch_ms=None, process_ms=None, size=None, rows=()):
    now, before = time.time(), _last_refresh["at"]
    if ok:
        _last_refresh["at"] = now
    record("refreshes", int(ok), now - before if ok and before else None, fetch_ms, process_ms,
           size, len({(r["trip"], r["day"]) for r in rows}), len(rows),
           sum(r["delay_min"] is not None for r in rows))


transit.on_refresh = record_refresh


def measured(tool):
    """Time an MCP tool and count its calls."""
    @functools.wraps(tool)
    def run(*args, **kwargs):
        start, ok = time.perf_counter(), 0
        try:
            result = tool(*args, **kwargs)
            ok = 1
            return result
        finally:
            record("tool_calls", ok, tool.__name__, (time.perf_counter() - start) * 1000)
    return run


def middle(values):
    values = [v for v in values if v is not None]
    return median(values) if values else None


def slowest(values):
    """95th percentile: 19 out of 20 were at least this fast."""
    values = sorted(v for v in values if v is not None)
    return values[-(-len(values) * 95 // 100) - 1] if values else None


def percent(part, whole):
    return round(100 * part / whole, 1) if whole else None


def summary(hours):
    now = time.time()
    with closing(connect()) as con:
        con.row_factory = sqlite3.Row
        def rows(table):
            return con.execute(f"SELECT * FROM {table} WHERE at > ? ORDER BY at",
                               (now - hours * 3600,)).fetchall()
        refreshes, calls, alerts = rows("refreshes"), rows("tool_calls"), rows("alerts")
        latest = con.execute("SELECT * FROM refreshes WHERE ok ORDER BY at DESC LIMIT 1").fetchone()
    good = [r for r in refreshes if r["ok"]]
    age = now - latest["at"] if latest else None
    if resting():
        health = "resting"
    elif age is None:
        health = "starting" if now - STARTED < 180 else "down"
    elif age > 180:
        health = "starting" if now - STARTED < 180 else "down"
    else:
        health = "healthy" if age < 75 and refreshes and refreshes[-1]["ok"] else "slow"
    work = middle([r["fetch_ms"] + r["process_ms"] for r in good])
    speed = middle([r["stop_times"] / r["process_ms"] * 1000 for r in good if r["process_ms"]])
    return {
        "health": health, "age_s": age, "uptime_s": now - STARTED,
        "interval_s": middle([r["gap"] for r in good]),
        "refreshes": len(good), "refresh_ok_pct": percent(len(good), len(refreshes)),
        "refresh_failed": len(refreshes) - len(good),
        "fetch_ms": middle([r["fetch_ms"] for r in good]),
        "fetch_p95_ms": slowest([r["fetch_ms"] for r in good]),
        "process_ms": middle([r["process_ms"] for r in good]),
        "busy_pct": None if work is None else round(work / 30000 * 100, 1),
        "speed": speed,
        "trains": latest["trains"] if latest else None,
        "trains_peak": max((r["trains"] for r in good), default=None),
        "stop_times": latest["stop_times"] if latest else None,
        "stop_times_total": sum(r["stop_times"] for r in good),
        "matched_pct": percent(latest["matched"], latest["stop_times"]) if latest else None,
        "bytes": latest["bytes"] if latest else None,
        "bytes_total": sum(r["bytes"] for r in good),
        "history": transit.query("SELECT COUNT(*) FROM delays")[0][0],
        "calls": len(calls), "call_ms": middle([c["ms"] for c in calls]),
        "call_p95_ms": slowest([c["ms"] for c in calls]),
        "calls_failed": sum(not c["ok"] for c in calls),
        "alerts": sum(a["ok"] for a in alerts), "alerts_failed": sum(not a["ok"] for a in alerts),
        "alert_ms": middle([a["ms"] for a in alerts if a["ok"]]),
    }


async def page(request):
    return HTMLResponse(PAGE)


async def api(request):
    try:
        hours = min(max(int(request.query_params.get("hours", 24)), 1), KEEP_DAYS * 24)
    except ValueError:
        hours = 24
    return JSONResponse(await run_in_threadpool(summary, hours))


routes = [Route("/metrics", page), Route("/api/metrics", api)]

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Server metrics</title>
<style>/*theme*/
main{max-width:1160px;margin:auto;padding:20px 16px 48px}h2{margin:28px 0 12px}
.top{display:flex;flex-wrap:wrap;gap:12px 20px;align-items:center;justify-content:space-between}
#health{display:inline-block;padding:8px 16px;border-radius:10px;font-size:22px;font-weight:800}#note{color:var(--dim);margin-top:6px}
.keep{display:flex;gap:12px;align-items:flex-start;margin-top:18px;cursor:pointer}.keep small{display:block}
.keep input{min-height:0;width:22px;height:22px;margin:2px 0 0;accent-color:var(--head);flex:none}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px}
.block{background:var(--card);border-radius:14px;padding:16px}
.block div{color:var(--dim);font-size:14px}.block strong{display:block;font-size:30px;font-weight:800;line-height:1.25;margin:4px 0;letter-spacing:-.02em}
@media(max-width:480px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}.block{padding:12px}.block strong{font-size:22px}}
</style></head><body><header class="platform"><div class="inside"><!--tabs--><h1>Server metrics</h1><div class="said">How the live feed, the tools and the alerts are doing.</div></div><div class="edge"></div></header><main>
<div class="top"><div><div id="health" role="status">Loading</div><div id="note"></div></div>
<label>Period <select id="hours"><option value="1">Last hour</option><option value="24" selected>Last 24 hours</option>
<option value="168">Last 7 days</option></select></label></div>
<label class="keep" id="keep" hidden><input type="checkbox" id="collect"> <span><b>Collect train history in the background</b>
<small>Off: it rests when no page is open. On: it keeps collecting in the background, so the <a href="/predictions">predictions</a> get more to learn from.</small></span></label>
<div id="groups"></div></main>
<script>
const $=i=>document.getElementById(i),none='No data yet';
const num=v=>v==null?none:Math.round(v).toLocaleString('en-US');
const ms=v=>v==null?none:v<1000?(v<10?v.toFixed(1):Math.round(v))+' ms':(v/1000).toFixed(1)+' s';
const size=v=>v==null?none:v<1e6?Math.round(v/1e3)+' KB':v<1e9?(v/1e6).toFixed(1)+' MB':(v/1e9).toFixed(2)+' GB';
const time=v=>v==null?none:v<60?Math.round(v)+' s':v<3600?Math.floor(v/60)+' min':v<86400?(v/3600).toFixed(1)+' h':(v/86400).toFixed(1)+' days';
const pct=v=>v==null?none:v+'%';
const shown=new Map();
const words={healthy:'✓ Healthy',slow:'! Running, but updates are slow or failing',starting:'… Starting',resting:'Resting, no page open',down:'✕ Down, no recent updates'};
const mins=v=>v==null?none:v.toFixed(2)+' min',part=v=>v==null?none:Math.round(v)+'%';
const versus=s=>{const d=Math.round(100*(s.model-s.same))/100;return d>0?
  ['Gap to the simple guess',d.toFixed(2)+' min','Guessing "same delay as now" still wins. This is the target to beat']:
  [d?'Lead over the simple guess':'Against the simple guess',d?(-d).toFixed(2)+' min':'Level',d?'Smaller miss than guessing "same delay as now"':'Same miss as guessing "same delay as now"']};
const learning=p=>{const s=p&&p.scores,q=s&&s.quality;if(!p)return[];
  const how=!p.library?'Needs the setup to be run again':p.kind=='live'?'On '+num(s.count)+' live arrivals':q?'On '+num(s.count)+' saved arrivals it had not seen':'Still learning';
  return[['Machine learning predictions',[
  ['Average miss',mins(q&&q.mae),how],
  ['Within 1 minute',part(q&&q.within1),'Of its predictions'],
  ['Within 2 minutes',part(q&&q.within2),'Of its predictions'],
  ['Better than average',part(q&&100*(1-s.model/s.average)),'Smaller miss than the usual delay'],
  q?versus(s):['Gap to the simple guess',none,''],
  ['Predictions made',num(p.made),'Five stops ahead, one per train and stop'],
  ['Checked so far',num(p.live_count),'Compared with the real arrival'],
  ['Learned from',num(p.trained_on),'Saved delays. Last trained '+(p.trained_at||'not yet')]]]]};
const groups=(d,p)=>[
 ['Refreshing',[
  ['Refresh rate',d.interval_s==null?none:'Every '+Math.round(d.interval_s)+' s','Typical time between updates'],
  ['Refreshes',num(d.refreshes),'Completed in this period'],
  ['Success rate',pct(d.refresh_ok_pct),d.refresh_failed+' failed'],
  ['Uptime',time(d.uptime_s),'Since the last start']]],
 ['Speed',[
  ['Feed download',ms(d.fetch_ms),'95% finish within '+ms(d.fetch_p95_ms)],
  ['Processing time',ms(d.process_ms),'Typical, per refresh'],
  ['Processing speed',d.speed==null?none:num(d.speed)+'/s','Train arrivals handled per second'],
  ['Capacity used',pct(d.busy_pct),'Share of each 30 s cycle spent working']]],
 ...learning(p),
 ['Data',[
  ['Trains tracked',num(d.trains),'Now. Peak '+num(d.trains_peak)],
  ['Arrivals per refresh',num(d.stop_times),'Upcoming train stops, latest refresh'],
  ['Arrivals processed',num(d.stop_times_total),'In this period'],
  ['Schedule match',pct(d.matched_pct),'Arrivals matched to the timetable'],
  ['Feed size',size(d.bytes),'Latest refresh'],
  ['Data processed',size(d.bytes_total),'In this period'],
  ['Delay history',num(d.history),'Records saved in total']]],
 ['MCP tools and alerts',[
  ['Tool calls',num(d.calls),d.calls_failed+' failed'],
  ['Tool response',ms(d.call_ms),'95% finish within '+ms(d.call_p95_ms)],
  ['Webhooks delivered',num(d.alerts),d.alerts_failed+' failed'],
  ['Alert delivery',ms(d.alert_ms),'From spotting a change to delivery']]]];
const el=(t,x,c)=>{const e=document.createElement(t);if(x!=null)e.textContent=x;if(c)e.className=c;return e};
async function load(){
  try{
    const r=await fetch('/api/metrics?hours='+$('hours').value);if(!r.ok)throw 0;const d=await r.json();
    let p=null;try{const a=await fetch('/api/predictions');if(a.ok)p=await a.json()}catch{}
    $('health').textContent=words[d.health];$('health').className=d.health;
    $('note').textContent=d.age_s==null?'Waiting for the first update':'Last update '+time(d.age_s)+' ago'+(d.health=='resting'?'. Open the train delays page to start updates.':'');
    $('groups').replaceChildren(...groups(d,p).flatMap(([name,blocks])=>{const g=el('div',null,'grid');
      g.append(...blocks.map(([label,value,note])=>{const b=el('div',null,'block');
        const v=el('strong',value),id=name+label;if(shown.has(id)&&shown.get(id)!=value&&label!='Uptime')v.classList.add('changed');shown.set(id,value);
        b.append(el('div',label),v,el('div',value==none?'':note));return b}));
      return [el('h2',name),g]}));
  }catch{$('health').textContent='✕ Can\\'t reach the server';$('health').className='down';$('note').textContent='Retrying every 5 seconds. Numbers below may be old.'}
}
fetch('/api/collect').then(async r=>{if(!r.ok)return;$('keep').hidden=false;$('collect').checked=(await r.json()).on});
$('collect').onchange=async()=>{await fetch('/api/collect',{method:'POST',body:JSON.stringify({on:$('collect').checked})});load()};
$('hours').onchange=()=>{shown.clear();load()};load();setInterval(()=>document.hidden||load(),5000);
</script></body></html>"""
PAGE = theme.finish(PAGE, "/metrics")
