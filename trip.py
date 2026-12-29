"""The 'Plan a trip' page: from one stop to another, with live times."""
from starlette.responses import HTMLResponse
from starlette.routing import Route

import theme


async def page(request):
    return HTMLResponse(PAGE)


routes = [Route("/trip", page)]

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Plan a trip</title>
<style>/*theme*/
main,.inside{max-width:760px}main{margin:auto;padding:20px 16px 48px}
form{background:var(--card);border-radius:14px;padding:18px;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
label{font-weight:650}label input,label select{width:100%;margin-top:6px;font-weight:400}.wide{grid-column:1/3}
.actions{display:flex;gap:10px;flex-wrap:wrap}
#msg{margin:16px 0;min-height:24px;color:var(--dim)}#msg.bad{color:var(--bad)}
.choices{display:grid;gap:10px}.choices button{text-align:left}.choices small{display:block;font-weight:400}
.option{background:var(--card);border-radius:14px;padding:18px;margin-bottom:16px}
.option header{display:flex;justify-content:space-between;gap:12px;align-items:baseline;flex-wrap:wrap;margin-bottom:6px}
.option h2{margin:0;font-size:22px}.step{display:grid;grid-template-columns:52px minmax(0,1fr) auto;gap:4px 14px;align-items:center;padding:12px 0;border-top:1px solid var(--line)}
.step b{display:block}.step .when{text-align:right;font-variant-numeric:tabular-nums;font-weight:650}.step .chip{margin-top:4px}
.walk{display:block;color:var(--dim);padding:10px 0 10px 66px}
@media(max-width:480px){form{grid-template-columns:minmax(0,1fr)}.wide{grid-column:1}.walk{padding-left:0}}
</style></head><body><header class="platform"><div class="inside"><!--tabs--><h1>Plan a trip</h1>
<div class="said" id="said">Pick two stops and see the next ways to get there.</div><div id="ride" hidden><!--train--></div></div><div class="edge"></div></header><main>
<form id="form"><label class="wide">Where<select id="where"><option value="ny-ace">New York subway</option></select></label>
<label>From<input id="from" required placeholder="Station or stop" autocomplete="off"></label><label>To<input id="to" required placeholder="Station or stop" autocomplete="off"></label>
<label>Leave at<input id="leave" type="time"></label><div class="actions" style="align-self:end"><button class="main">Find trips</button><button type="button" id="swap">Swap</button></div></form>
<div id="msg" role="status"></div><div id="out"></div></main>
<script>
const $=i=>document.getElementById(i),el=(t,x,c)=>{const e=document.createElement(t);if(x!=null)e.textContent=x;if(c)e.className=c;return e};
/*train*/
const mta={A:'2850AD',C:'2850AD',E:'2850AD',B:'FF6319',D:'FF6319',F:'FF6319',FX:'FF6319',M:'FF6319',G:'6CBE45',J:'996633',Z:'996633',L:'A7A9AC',N:'FCCC0A',Q:'FCCC0A',R:'FCCC0A',W:'FCCC0A',S:'6E7278',
  1:'EE352E',2:'EE352E',3:'EE352E',4:'00933C',5:'00933C',6:'00933C','6X':'00933C',7:'B933AD','7X':'B933AD'};
let saved={},trip=null,timer,turn=0;
try{const c=JSON.parse(localStorage.getItem('commute')||'{}');if(c.feed&&c.feed.key)saved={feed:c.feed,name:c.label}}catch{}
const say=(t,bad)=>{$('msg').textContent=t||'';$('msg').className=bad?'bad':''};
const ask=async(a,b)=>{try{const r=await fetch('/api/commute/'+a,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});return await r.json()}
  catch{return{status:'offline',message:"Can't reach the server. Trying again soon."}}};
async function places(){const r=await ask('free',{});if(!r.places)return;const now=$('where').value;
  const list=r.places.filter(p=>p.id!='ny-ace'&&!/NYC Subway/.test(p.name)).map(p=>new Option([p.place,p.name].filter(Boolean).join(': '),p.id)).sort((a,b)=>a.text.localeCompare(b.text));
  $('where').replaceChildren(new Option('New York subway','ny-ace'),...(saved.feed?[new Option(saved.name+' (your key)','saved')]:[]),...list);
  $('where').value=now;if($('where').selectedIndex<0)$('where').selectedIndex=0}
function card(o){const c=el('article',null,'option'),h=el('header');
  h.append(el('h2',o.leave+' to '+o.arrive),el('span',o.minutes+' min, '+(o.changes?o.changes+(o.changes>1?' changes':' change'):'no changes')));c.append(h);
  for(const s of o.steps){if(s.walk){c.append(el('div',(s.walk.startsWith('Change')?s.walk:'Walk: '+s.walk)+', '+s.minutes+' min','walk'));continue}
    const d=el('div',null,'step'),m=el('div'),w=el('div',null,'when'),late=/late/.test(s.status)&&+s.status.match(/\\d+/)[0]>=3;
    m.append(el('b',s.from+' to '+s.to),el('small',(s.toward?'Toward '+s.toward+', ':'')+s.stops+(s.stops>1?' stops':' stop')),el('br'),
      el('span',s.status=='timetable only'?'Timetable only':s.status.replace('live, ','Live, ').replace(/^live$/,'Live'),'chip '+(s.status=='timetable only'?'':late?'late':'live')));
    w.append(el('div',s.leaves),el('div',s.arrives));d.append(paint(el('span',s.take,'tile'),s.color||($('where').value=='ny-ace'?mta[s.take]:'')),m,w);c.append(d)}
  return c}
async function find(){clearTimeout(timer);const t=++turn;if(!trip)return;wait(0,1);if(!$('out').children.length)say('Looking for trips');
  const r=await ask('trip',trip);if(t!=turn)return;
  if(r.status=='ok'){say(r.note||'');$('said').textContent=r.from+' to '+r.to+', as of '+r.as_of;$('ride').hidden=false;$('out').replaceChildren(...r.options.map(card));
    wait(30,30);timer=setTimeout(()=>document.hidden||find(),30000);return}
  if(r.status=='choose_stop'){$('ride').hidden=true;say('Which '+(r.which=='from'?'starting stop':'destination')+'?');const box=el('div',null,'choices');
    box.append(...r.stops.map(s=>{const b=el('button',s.name);b.append(el('small',s.routes));b.onclick=()=>{trip[r.which]=s.id;$(r.which).value=s.name;$('out').replaceChildren();find()};return b}));
    $('out').replaceChildren(box);return}
  if(r.status=='loading'||r.status=='offline'){say(r.message);timer=setTimeout(find,4000);return}
  $('ride').hidden=true;$('out').replaceChildren();say(r.message||'That did not work.',true)}
const feed=()=>$('where').value=='saved'?saved.feed:{id:$('where').value};
$('form').onsubmit=e=>{e.preventDefault();trip={feed:feed(),from:$('from').value,to:$('to').value,leave:$('leave').value};$('out').replaceChildren();find()};
$('swap').onclick=()=>{const a=$('from').value;$('from').value=$('to').value;$('to').value=a;
  if(trip){[trip.from,trip.to]=[trip.to,trip.from];$('out').replaceChildren();find()}};
$('where').onchange=()=>{trip=null;clearTimeout(timer);turn++;$('ride').hidden=true;$('out').replaceChildren();say('')};
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&trip&&!$('ride').hidden)find()});
const from=new URLSearchParams(location.hash.slice(1));  // links made in the chat
places().then(()=>{if(!from.get('from'))return;$('where').value=from.get('id')||'ny-ace';if($('where').selectedIndex<0){$('where').append(new Option('Your agency',from.get('id')));$('where').value=from.get('id')}
  $('from').value=from.get('a')||from.get('from');$('to').value=from.get('b')||from.get('to');$('leave').value=from.get('leave')||'';
  trip={feed:feed(),from:from.get('from'),to:from.get('to'),leave:$('leave').value};history.replaceState(null,'','/trip');find()});
</script></body></html>"""
PAGE = theme.finish(PAGE, "/trip")
