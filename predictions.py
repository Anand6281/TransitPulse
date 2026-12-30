"""The Predictions page: what the model expects for each train, and how good it is."""
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

import forecast
import theme
import transit


async def page(request):
    return HTMLResponse(PAGE)


async def api(request):
    if transit.DB_PATH.exists():
        forecast.keep_trained()
    return JSONResponse(await run_in_threadpool(forecast.report))


routes = [Route("/predictions", page), Route("/api/predictions", api)]

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Delay predictions</title>
<style>/*theme*/
main{max-width:1160px;margin:auto;padding:20px 16px 48px}
section{background:var(--card);border-radius:14px;padding:18px;margin-bottom:20px}
section h2{margin:0 0 4px}section p{margin:0 0 14px}
.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:20px}
.block{background:var(--card);border-radius:14px;padding:16px}.block div{color:var(--dim);font-size:14px}
.block strong{display:block;font-size:28px;font-weight:800;line-height:1.25;margin:4px 0;letter-spacing:-.02em}
.two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px;align-items:start}
.lane{display:grid;grid-template-columns:200px minmax(0,1fr) 92px;gap:4px 14px;align-items:center;padding:7px 0}
.lane i{display:block;height:16px;border-radius:0 4px 4px 0;background:var(--link);opacity:.45}.lane.best i{opacity:1}
.lane b{font-variant-numeric:tabular-nums;text-align:right}.lane.best span{font-weight:750}
.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse}
th{text-align:left;color:var(--dim);font-size:14px;font-weight:600}
th,td{padding:8px 12px 8px 0;border-bottom:1px solid var(--line)}td{font-variant-numeric:tabular-nums}
td.stop{font-weight:650;min-width:130px}td small{display:block;font-weight:400}td .chip{white-space:nowrap}
.pager{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-top:14px;font-weight:650}
.pager button{min-width:110px}.pager button:disabled{opacity:.45;cursor:default;box-shadow:none;transform:none;border-color:var(--line)}
@media(max-width:860px){.two{grid-template-columns:minmax(0,1fr);gap:0}.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:480px){.lane{grid-template-columns:minmax(0,1fr) 92px}.lane i{grid-row:2;grid-column:1/3}.block{padding:12px}.block strong{font-size:22px}}
</style></head><body><header class="platform"><div class="inside"><!--tabs--><h1>Delay predictions</h1>
<div class="said" id="live" role="status">Loading</div><!--train--></div><div class="edge"></div></header><main>
<section><h2>What the model expects now</h2><p class="dim">For each moving train, how late it will be five stops from here. The biggest expected changes come first.</p>
<div class="scroll"><table id="table"><thead><tr><th>Line</th><th>Now at</th><th>Late now</th><th>Five stops ahead</th><th>Arrives</th><th>Model expects</th><th>MTA expects</th></tr></thead><tbody id="rows"></tbody></table></div>
<div class="empty" id="none">Loading</div>
<nav class="pager" id="pager" aria-label="Pages of predictions" hidden><button type="button" id="prev">Previous</button><span id="where" role="status"></span><button type="button" id="nextpage">Next</button></nav></section>
<h2 id="how">How accurate the model is</h2><p class="dim" id="basis"></p><div class="grid" id="quality"></div>
<div class="two"><section><h2>Model against simpler methods</h2><p class="dim">Average miss in minutes. Shorter is better.</p><div id="race"></div></section>
<section><h2>What the model relies on</h2><p class="dim">How many minutes worse it gets when that clue is scrambled.</p><div id="reliance"></div></section></div>
<section id="checkbox"><h2>Predictions checked against real arrivals</h2><p class="dim">The newest ones, once the train got there.</p><div class="scroll"><table id="checked"><thead><tr><th>Line</th><th>Stop</th><th>Arrived</th><th>Model expected</th><th>Really was</th><th>Miss</th></tr></thead><tbody id="done"></tbody></table></div><div class="empty" id="notyet"></div></section>
<h2>Training and speed</h2><div class="grid" id="training"></div></main>
<script>
const $=i=>document.getElementById(i),el=(t,x,c)=>{const e=document.createElement(t);if(x!=null)e.textContent=x;if(c)e.className=c;return e};
const colors={A:'2850AD',C:'2850AD',E:'2850AD',H:'6E7278',FS:'6E7278'},shown={H:'S',FS:'S'};
const methods={average:'Usual delay (average)',same:'Same delay as now',model:'Machine learning',mta:"MTA's own estimate"};
const num=v=>v==null?'None yet':Math.round(v).toLocaleString('en-US'),min=v=>v.toFixed(2)+' min',pct=v=>Math.round(v)+'%';
const late=v=>{const r=Math.round(v*10)/10;return r>=.1?r+' min late':r<=-.1?-r+' min early':'On time'};
const chip=v=>{const c=el('td');c.append(el('span',late(v),'chip '+(v>=10?'very_late':v>=3?'late':'on_time')));return c};
const line=r=>{const c=el('td');c.append(paint(el('span',shown[r]||r,'tile'),colors[r]));return c};
const lanes=(box,rows)=>{const most=Math.max(...rows.map(r=>r.v),.0001);box.replaceChildren(...rows.map(r=>{const d=el('div',null,'lane'+(r.best?' best':'')),b=el('i');
  b.style.width=Math.max(1,100*r.v/most)+'%';d.append(el('span',r.name),b,el('b',r.text));return d}))};
const blocks=(box,list)=>box.replaceChildren(...list.map(([a,b,c])=>{const d=el('div',null,'block');d.append(el('div',a),el('strong',b),el('div',c));return d}));
const versus=s=>{const d=Math.round(100*(s.model-s.same))/100;return d>0?
  ['Gap to the simple guess',d.toFixed(2)+' min','Guessing "same delay as now" still wins. This is the target to beat']:
  [d?'Lead over the simple guess':'Against the simple guess',d?(-d).toFixed(2)+' min':'Level',d?'Smaller miss than guessing "same delay as now"':'Same miss as guessing "same delay as now"']};
/*train*/
let r=null,at=0;
function table(){
  const pages=Math.max(1,Math.ceil(r.now.length/8));at=Math.min(at,pages-1);
  $('rows').replaceChildren(...r.now.slice(at*8,at*8+8).map(t=>{const tr=el('tr'),a=el('td',t.at,'stop');a.append(el('small',t.direction+'bound'));
    tr.append(line(t.route),a,el('td',late(t.now)),el('td',t.stop,'stop'),el('td',t.arrives),t.model==null?el('td','Not ready'):chip(t.model),el('td',late(t.mta)));return tr}));
  $('table').hidden=!r.now.length;$('none').textContent=r.now.length?'':!r.library?'':'Waiting for the next live update.';
  $('pager').hidden=pages<2;$('where').textContent='Page '+(at+1)+' of '+pages;$('prev').disabled=!at;$('nextpage').disabled=at==pages-1}
$('prev').onclick=()=>{at--;table()};$('nextpage').onclick=()=>{at++;table()};
async function load(){
  try{const a=await fetch('/api/predictions');if(!a.ok)throw 0;r=await a.json()}catch{return}
  table();const s=r.scores,q=s&&s.quality;
  $('basis').textContent=!r.library?'Machine learning needs one more package. Run the setup again, then restart the server.':
    r.kind=='live'?'Measured live on '+num(s.count)+' real arrivals since '+r.since+', predicting '+r.ahead+' stops ahead.':
    q?'Tested on '+num(s.count)+' saved arrivals the model had never seen, predicting '+r.ahead+' stops ahead. Live scores take over after 50 arrivals ('+r.live_count+' so far).':
    r.busy||!r.trained_on?'Learning from saved train history.':'Needs about '+num(r.needed)+' saved delays to learn from. '+num(r.trained_on)+' so far.';
  blocks($('quality'),q?[['Average miss',min(q.mae),'Also called MAE'],['Within 1 minute',pct(q.within1),'Of its predictions'],
    ['Within 2 minutes',pct(q.within2),'Of its predictions'],['Big misses score',min(q.rmse),'Also called RMSE. Large errors count more'],
    ['Better than average',pct(100*(1-s.model/s.average)),'Smaller miss than the usual delay'],
    versus(s),
    ['Leaning',Math.abs(q.bias)<.05?'Balanced':Math.abs(q.bias).toFixed(2)+' min',Math.abs(q.bias)<.05?'No tilt to late or early':q.bias>0?'Tends to expect too much delay':'Tends to expect too little delay'],
    [r.kind=='live'?'Arrivals checked':'Arrivals tested',num(s.count),r.kind=='live'?'Real trains, live':'From saved history']]:[]);
  const rows=q?Object.keys(methods).filter(m=>s[m]!=null).sort((a,b)=>s[a]-s[b]):[];
  lanes($('race'),rows.map(m=>({name:methods[m],v:s[m],text:min(s[m]),best:m=='model'})));
  lanes($('reliance'),r.reliance.filter(x=>x.minutes>=.005).slice(0,6).map(x=>({name:x.input,v:x.minutes,text:'+'+min(x.minutes),best:false})));
  $('done').replaceChildren(...r.checked.map(c=>{const tr=el('tr');tr.append(line(c.route),el('td',c.stop,'stop'),el('td',c.time),el('td',late(c.model)),el('td',late(c.actual)),el('td',min(Math.abs(c.model-c.actual))));return tr}));
  $('checked').hidden=!r.checked.length;$('notyet').textContent=r.checked.length?'':'None yet. The first ones appear about 10 to 15 minutes after predictions start.';
  blocks($('training'),[['Method','Gradient boosting','Many small decision trees, each fixing the last one'],
    ['Learned from',num(r.trained_on),'Saved train delays'],['Training examples',num(r.examples),'Pairs of stops on the same trip'],
    ['Last trained',r.trained_at||'Not yet','Again every '+r.retrain_h+' hours while running'],['Training time',r.train_s==null?'None yet':r.train_s.toFixed(1)+' s','On this computer'],
    ['Prediction time',r.predict_ms==null?'None yet':r.predict_ms.toFixed(1)+' ms','For all trains at once'],['New predictions','Every 31 s','With each live update'],['Predictions made',num(r.made),'One per train and stop']])}
let es,away;
function connect(){es=new EventSource('/events');  // keeps the feed running while this page is open
  es.onmessage=m=>{const d=JSON.parse(m.data);$('next').hidden=false;wait(d.next_in,d.every);
    $('live').className='said'+(d.error?' err':'');$('live').textContent=d.error?'Update failed, retrying':'Live, updated '+d.updated;load()};
  es.onerror=()=>{$('next').hidden=true;$('live').className='said err';$('live').textContent='Disconnected, reconnecting'}}
connect();load();setInterval(()=>r&&r.ready||load(),4000);
document.addEventListener('visibilitychange',()=>{clearTimeout(away);
  if(document.hidden)away=setTimeout(()=>{es.close();$('next').hidden=true;$('live').textContent='Paused while this tab was in the background'},300000);
  else if(es.readyState==2)connect()});
</script></body></html>"""
PAGE = theme.finish(PAGE, "/predictions")
