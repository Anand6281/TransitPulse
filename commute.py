"""The 'My commute' page: pick a city or paste a link, choose a stop, see live arrivals."""
from pathlib import Path
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.routing import Route

import feeds
import planner
import theme
import transit

ICONS = Path(__file__).resolve().parent / "icons"


async def page(request):
    return HTMLResponse(PAGE)


async def manifest(request):
    return JSONResponse({
        "name": "My commute", "short_name": "My commute", "start_url": "/commute", "scope": "/",
        "display": "standalone", "background_color": "#1746a2", "theme_color": "#1746a2",
        "icons": [{"src": f"/icons/{n}.png", "sizes": f"{n}x{n}", "type": "image/png"}
                  for n in (192, 512)]}, media_type="application/manifest+json")


async def icon(request):
    name = request.path_params["name"]
    if name not in ("180.png", "192.png", "512.png"):
        return JSONResponse({"error": "not found"}, 404)
    return FileResponse(ICONS / name)


def coordinates(body):
    if body.get("lat") is None:
        return None, None
    return float(body["lat"]), float(body["lon"])


def answer(action, body):
    spec = body.get("feed") or {}
    lat, lon = coordinates(body)
    text = str(body.get("text") or "")[:100]
    if action == "places":
        places, complete = feeds.find_places(text, lat, lon)
        return {"places": places, "complete": complete}
    if action == "free":
        places, complete = feeds.free_places()
        return {"places": places, "complete": complete}
    if action == "check":
        return feeds.check(spec)
    if action == "trip":
        return planner.plan(spec, str(body.get("from") or "")[:100], str(body.get("to") or "")[:100],
                            str(body.get("leave") or "")[:20])
    if action == "stops":
        return {"stops": feeds.find_stops(spec, text, lat, lon)}
    if action == "arrivals":
        return feeds.arrivals(spec, str(body.get("stop") or ""))
    return {"status": "error", "message": "Unknown request."}


async def api(request):
    import dashboard  # here, because dashboard.py imports this file
    origin, host = request.headers.get("origin"), request.headers.get("host", "")
    local = host.rsplit(":", 1)[0] in ("localhost", "127.0.0.1")
    if (origin and urlsplit(origin).netloc != host) or not (dashboard.PUBLIC_URL or local):
        return JSONResponse({"error": "forbidden"}, 403)
    try:
        body = await request.json()
        result = await run_in_threadpool(answer, request.path_params["action"], body)
    except feeds.FeedError as error:
        result = {"status": error.status, "message": str(error)}
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        transit.log("Commute request failed:", type(error).__name__)
        result = {"status": "error", "message": "That didn't work. Check what you entered."}
    except Exception as error:  # the name only, since details could include a key
        transit.log("Commute request failed:", type(error).__name__)
        result = {"status": "error", "message": "Live data isn't available right now. Trying again soon."}
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


routes = [Route("/commute", page), Route("/manifest.webmanifest", manifest),
          Route("/icons/{name}", icon), Route("/api/commute/{action}", api, methods=["POST"])]

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>My commute</title>
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/icons/180.png">
<link rel="icon" href="/icons/192.png"><meta name="theme-color" content="#1746a2">
<style>/*theme*/
main,.inside{max-width:680px}main{margin:auto;padding:20px 16px 48px}
p{margin:0 0 12px}h2{margin:6px 0 14px;font-size:22px}
label{display:block;margin:0 0 14px;font-weight:650}label small{font-weight:400;display:block}
label input,label select{width:100%;margin-top:6px;font-weight:400}
.row{display:flex;gap:10px;flex-wrap:wrap}.row input{flex:1;min-width:180px}
button.text{border:0;background:none;box-shadow:none;color:var(--link);padding:6px 0;margin-right:18px;text-decoration:underline;text-underline-offset:3px}
.list{list-style:none;padding:0;margin:16px 0}.list li{margin-bottom:10px}
.list button{width:100%;text-align:left;padding:12px 16px}.list small{display:block;font-weight:400}
details{margin-top:22px;border-top:2px solid var(--line);padding-top:16px}summary{cursor:pointer;font-weight:700;color:var(--link)}
details form{margin-top:14px}
.arr{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:4px 14px;align-items:center;
background:var(--card);border-radius:14px;padding:14px 16px;margin-bottom:10px}
.arr .tile{min-width:48px;min-height:48px;max-width:104px;font-size:18px;overflow-wrap:anywhere}
.arr .to{overflow-wrap:anywhere;font-weight:650}.arr .chip{margin-top:4px}
.arr .min{font-size:28px;line-height:1.1;font-weight:800;text-align:right;font-variant-numeric:tabular-nums}
.arr .min small{font-weight:400}.gone .min{font-size:18px;text-decoration:line-through}
.arr.here{outline:3px solid var(--edge)}
</style></head><body><header class="platform"><div class="inside"><!--tabs--><h1 id="title">My commute</h1>
<div class="said" id="sub">Live arrivals for your stop.</div><div class="said" id="msg" role="status"></div>
<div id="ride" hidden><!--train--></div></div><div class="edge"></div></header><main>

<section id="city"><h2>Where are you?</h2>
<label>Places with free live feeds<small>Pick one and it starts right away, no key needed.</small>
<select id="free"><option value="">Loading places</option></select></label>
<p class="dim">Or search every agency, including ones that need a key:</p>
<form class="row" id="search"><input id="q" placeholder="City, state or agency" aria-label="City, state or agency"><button class="main">Search</button>
<button type="button" id="near">Use my location</button></form><ul class="list" id="places"></ul>
<details id="paste"><summary>Paste a transit link instead</summary><form id="link">
<label>Realtime link<small>The agency's GTFS Realtime "trip updates" link.</small><input id="rt" type="url" required placeholder="https://"></label>
<label id="schedbox" hidden>Schedule link<small>The agency's GTFS zip. It has the stop names.</small><input id="sched" type="url" placeholder="https://"></label>
<button class="main">Use this link</button></form></details></section>

<section id="keybox" hidden><h2 id="keytitle">This agency needs a key</h2>
<p><a id="keyhelp" target="_blank" rel="noopener noreferrer">Get a key from the agency</a></p>
<form id="keyform"><label>API key<small>Saved only in this browser. It is sent through this site to the agency, and not stored here.</small>
<input id="key" type="password" autocomplete="off" required></label>
<div id="keyhow" hidden><label>How the agency takes the key<small>Its instructions will say.</small>
<select id="keyin"><option value="link">In the link</option><option value="header">In a request header</option></select></label>
<label>Name of the key<small>For example key, api_key or Authorization.</small><input id="keyname" value="api_key"></label></div>
<button class="main">Continue</button> <button type="button" class="text again">Change city</button></form></section>

<section id="stops" hidden><h2>Which stop?</h2>
<form class="row" id="stopform"><input id="sq" placeholder="Stop or station name" aria-label="Stop or station name"><button class="main">Search</button>
<button type="button" id="stopnear">Stops near me</button></form><ul class="list" id="stoplist"></ul>
<button class="text again">Change city</button></section>

<section id="board" hidden><label>Toward<select id="toward"></select></label><div id="arrivals"></div>
<button class="text" id="other">Change stop</button><button class="text again">Change city</button></section>
</main><script>
const $=i=>document.getElementById(i);
let me={feed:null,label:'',stop:null,toward:''},timer,turn=0;
try{me=Object.assign(me,JSON.parse(localStorage.getItem('commute')||'{}'))}catch{}
const save=()=>{try{localStorage.setItem('commute',JSON.stringify(me))}catch{}};
const el=(t,x,c)=>{const e=document.createElement(t);if(x!=null)e.textContent=x;if(c)e.className=c;return e};
const say=(t,bad)=>{$('msg').textContent=t||'';$('msg').className='said'+(bad?' bad':'')};
const ask=async(a,b)=>{try{const r=await fetch('/api/commute/'+a,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});
  return await r.json()}catch{return{status:'offline',message:"Can't reach the server. Trying again soon."}}};
function show(id){clearTimeout(timer);turn++;for(const s of['city','keybox','stops','board'])$(s).hidden=s!=id;$('ride').hidden=id!='board';say('');
  if(id=='city'){$('free').value='';free()}
  $('title').textContent=id=='board'?me.stop.name:'My commute';
  $('sub').textContent=id=='city'?'Live arrivals for your stop.':me.label}
const where=()=>new Promise((ok,no)=>navigator.geolocation?navigator.geolocation.getCurrentPosition(
  p=>ok({lat:p.coords.latitude,lon:p.coords.longitude}),()=>no(),{timeout:15000}):no());
const pick=(list,items,line,go)=>list.replaceChildren(...items.map(i=>{const li=el('li'),b=el('button',i.name);
  b.append(el('small',line(i)));b.onclick=()=>go(i);li.append(b);return li}));

async function free(){if($('free').options.length>1)return;const r=await ask('free',{}),groups=new Map();
  if(!r.places){$('free').options[0].textContent='Unavailable, trying again';return setTimeout(free,5000)}
  for(const p of r.places){const parts=p.place.split(', '),state=p.mine?'Added by you':parts.at(-1)||'Other';
    if(!groups.has(state))groups.set(state,[]);
    groups.get(state).push(new Option((parts.length>1?parts[0]+': ':'')+p.name,p.id))}
  const order=[...groups.keys()].sort((a,b)=>(b=='Added by you')-(a=='Added by you')||a.localeCompare(b));
  $('free').replaceChildren(new Option('Choose a place',''),...order.map(s=>{const g=el('optgroup');g.label=s;
    g.append(...groups.get(s).sort((a,b)=>a.text.localeCompare(b.text)));return g}))}
$('free').onchange=()=>{const o=$('free').selectedOptions[0];if(!o.value)return;
  me={feed:{id:o.value},label:o.text,stop:null,toward:''};check()};
async function places(b){say('Searching');const t=turn,r=await ask('places',b);if(t!=turn)return;
  if(!r.places)return say(r.message,true);
  pick($('places'),r.places,p=>[p.place,p.needs_key?'needs a free key':''].filter(Boolean).join(', '),
    p=>{me={feed:{id:p.id},label:p.name,stop:null,toward:''};check()});
  say(r.places.length?(r.complete?'':'The full US list is unavailable right now, so only a few cities are shown.')
    :'No live feed found there. Try the state or agency name, or paste a link.')}
$('search').onsubmit=e=>{e.preventDefault();places({text:$('q').value})};
$('near').onclick=async()=>{say('Finding you');try{places(await where())}catch{say('Location is off or blocked. Search by city instead.',true)}};
$('link').onsubmit=e=>{e.preventDefault();me={feed:{rt:$('rt').value.trim(),schedule:$('sched').value.trim()},label:'',stop:null,toward:''};check()};

async function check(){
  clearTimeout(timer);const t=++turn;say('Checking the live feed');const r=await ask('check',{feed:me.feed});if(t!=turn)return;
  if(r.name)me.label=r.name;
  if(r.id&&me.feed.rt){me.feed={id:r.id,key:r.key||me.feed.key};}
  else if(r.status=='ok'&&r.key)me.feed.key=r.key;
  if(r.status=='ok'){save();return me.stop?board():stops()}
  if(r.status=='needs_key'){show('keybox');$('keytitle').textContent=(r.name||'This agency')+' needs a key';
    const help=/^https?:/.test(r.key_help||'');$('keyhelp').hidden=!help;if(help)$('keyhelp').href=r.key_help;
    $('keyhow').hidden=!r.custom;return say(me.feed.key?r.message:'',true)}
  if(r.status=='needs_schedule'){show('city');$('paste').open=true;$('schedbox').hidden=false;$('sched').focus();return say(r.message)}
  if(r.status=='loading'||r.status=='offline'){say(r.message);timer=setTimeout(check,4000);return}
  if($('city').hidden&&$('keybox').hidden)show('city');say(r.message||'That did not work.',true)}
$('keyform').onsubmit=e=>{e.preventDefault();me.feed.key=$('key').value.trim();
  if(!$('keyhow').hidden){me.feed.key_in=$('keyin').value;me.feed.key_name=$('keyname').value.trim()}check()};

function stops(){show('stops');$('stoplist').replaceChildren();$('sq').value='';$('sq').focus()}
async function find(b){say('Searching');const t=turn,r=await ask('stops',{feed:me.feed,...b});if(t!=turn)return;
  if(!r.stops)return say(r.message,true);
  pick($('stoplist'),r.stops,s=>s.routes,s=>{me.stop={id:s.id,name:s.name};me.toward='';save();board()});
  say(r.stops.length?'':'No stops match.')}
$('stopform').onsubmit=e=>{e.preventDefault();find({text:$('sq').value})};
$('stopnear').onclick=async()=>{say('Finding you');try{find(await where())}catch{say('Location is off or blocked. Search by name instead.',true)}};

const words=a=>({on_time:'On time',late:a.delay_min+' min late',early:-a.delay_min+' min early',live:'Live',
  scheduled:'Scheduled, no live data',canceled:'Canceled',skipped:'Not stopping here'})[a.status];
/*train*/let last=[];
function draw(){
  const ways=[...new Set([...last.map(a=>a.toward).filter(Boolean),me.toward].filter(Boolean))].sort();
  $('toward').replaceChildren(new Option('All directions',''),...ways.map(w=>new Option(w,w)));$('toward').value=me.toward;
  $('arrivals').replaceChildren(...last.filter(a=>!me.toward||a.toward==me.toward).slice(0,12).map(a=>{
    const off=a.status=='canceled'||a.status=='skipped',d=el('div',null,'arr'+(off?' gone':a.minutes?'':' here')),m=el('div',null,'to');
    m.append(el('div',a.toward||'Direction not given'),el('span',words(a),'chip '+a.status));
    const r=el('div',off?a.at:a.minutes?a.minutes+' min':'Now','min');if(!off){r.append(el('br'),el('small',a.at))}
    d.append(paint(el('span',a.route,'tile'),a.color),m,r);return d}));
  if(!$('arrivals').children.length)$('arrivals').append(el('p','Nothing due in the next 2 hours.','dim'))}
$('toward').onchange=()=>{me.toward=$('toward').value;save();draw()};
async function board(){show('board');wait(0,1);$('arrivals').replaceChildren();say('Loading arrivals');refresh()}
async function refresh(){clearTimeout(timer);wait(0,1);const t=turn,r=await ask('arrivals',{feed:me.feed,stop:me.stop.id});if(t!=turn)return;
  if(r.arrivals){last=r.arrivals;draw();say('Updated '+r.updated)}
  else if(r.status=='needs_key')return check();
  else say(r.message,r.status=='error');
  const s=r.arrivals?30:5;wait(s,s);timer=setTimeout(()=>document.hidden||refresh(),s*1000)}
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&!$('board').hidden)refresh()});
$('other').onclick=()=>{me.stop=null;save();stops()};
for(const b of document.querySelectorAll('.again'))b.onclick=()=>{me={feed:null,label:'',stop:null,toward:''};save();
  $('key').value='';$('places').replaceChildren();show('city')};

const from=new URLSearchParams(location.hash.slice(1));  // links made by the MCP tool
if(from.get('id')||from.get('rt')){
  const feed=from.get('id')?{id:from.get('id')}:{rt:from.get('rt'),schedule:from.get('schedule')||''};
  if(!me.feed||(feed.id?me.feed.id!=feed.id:me.feed.rt!=feed.rt))me={feed,label:'',stop:null,toward:''};
  history.replaceState(null,'','/commute')}
if(me.feed)check();else show('city');
</script></body></html>"""
PAGE = theme.finish(PAGE, "/commute")
