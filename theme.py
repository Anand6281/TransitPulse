"""The look shared by every page: a subway platform, with a train that counts down to the next update."""

CSS = """
:root{--bg:#eaf1fc;--card:#fff;--ink:#0f1b3a;--dim:#4d5b7c;--line:#cfdbf0;--head:#1746a2;--link:#1746a2;
--edge:#ffc629;--edge2:#d99b00;--ok:#0f6b3e;--okbg:#d8f5e4;--late:#8a4b00;--latebg:#ffe9c2;
--bad:#a81c2b;--badbg:#ffdcdc;--mutebg:#e4eaf5;color-scheme:light}
@media(prefers-color-scheme:dark){:root{--bg:#0d1630;--card:#172447;--ink:#eef3ff;--dim:#a9b7d8;--line:#2c3c68;
--head:#1a4bb0;--link:#9dc0ff;--ok:#7be3aa;--okbg:#123f36;--late:#ffcb70;--latebg:#473617;
--bad:#ffa3a3;--badbg:#4d2136;--mutebg:#26355e;color-scheme:dark}}
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 "Segoe UI Variable Text","Segoe UI",system-ui,sans-serif}
h1{font-size:32px;line-height:1.15;margin:0;font-weight:800;letter-spacing:-.025em;overflow-wrap:anywhere}
h2{font-size:19px;font-weight:750;margin:0 0 12px}
a{color:var(--link)}:focus-visible{outline:3px solid var(--edge2);outline-offset:2px}
.platform{background:var(--head);color:#fff}
.platform :focus-visible{outline-color:#fff}
.inside{max-width:1160px;margin:auto;padding:14px 16px 16px}
.update{background:var(--edge);color:#0f1b3a;text-align:center;font-weight:650;padding:9px 16px}.update a{color:#0f1b3a}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 18px -12px}
.tabs a{color:#fff;text-decoration:none;font-weight:650;padding:8px 12px;border-radius:8px}
.tabs a:hover{background:rgba(255,255,255,.16)}
.tabs a[aria-current]{background:#fff;color:#1746a2}
.edge{height:12px;background:radial-gradient(circle,var(--edge2) 2.4px,transparent 2.9px) 0 0/12px 12px var(--edge)}
.said{margin-top:4px;color:#dbe7ff}.said.err,.said.bad{color:#ffe08a;font-weight:650}
.next{margin-top:12px;font-variant-numeric:tabular-nums;font-weight:650}
.track{position:relative;height:34px;margin-top:2px}
.track:before{content:"";position:absolute;inset:auto 0 3px;height:4px;border-radius:2px;background:rgba(255,255,255,.4)}
.track:after{content:"";position:absolute;right:0;bottom:-3px;width:16px;height:16px;border-radius:50%;background:#fff;border:4px solid #0f1b3a}
.train{position:absolute;bottom:7px;left:0;width:74px;height:24px;transition:left .3s linear}
.train.back{transition:none}
input,select,button{font:inherit;color:inherit;border-radius:10px;padding:9px 13px;min-height:46px}
input,select{background:var(--card);border:2px solid var(--line)}
input:hover,select:hover{border-color:var(--link)}
button{cursor:pointer;font-weight:700;background:var(--card);border:2px solid var(--line);
box-shadow:0 3px 0 var(--line);transition:transform .08s,box-shadow .08s,background .15s}
button:hover{border-color:var(--link)}
button:active{transform:translateY(3px);box-shadow:0 0 0 var(--line)}
button.main{background:var(--edge);border-color:var(--edge);color:#0f1b3a;box-shadow:0 3px 0 var(--edge2)}
button.main:hover{background:#ffd453}button.main:active{box-shadow:0 0 0 var(--edge2)}
.tile{display:inline-grid;place-items:center;min-width:38px;min-height:38px;padding:4px 9px;border-radius:9px;
font-weight:800;line-height:1.1;text-align:center;background:var(--mutebg)}
.chip{display:inline-block;padding:3px 10px;border-radius:7px;font-weight:650;font-size:14px;background:var(--mutebg);color:var(--dim)}
.on_time,.live,.healthy{background:var(--okbg);color:var(--ok)}
.late,.early,.slow,.starting{background:var(--latebg);color:var(--late)}
.very_late,.canceled,.skipped,.down{background:var(--badbg);color:var(--bad)}
small,.dim,.empty{color:var(--dim);font-size:14px}
@keyframes changed{0%,35%{background:var(--edge);color:#0f1b3a}}
.changed{animation:changed 2.2s ease-out}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
"""

TRAIN = """<div class="next" id="next"><span id="left"></span><div class="track" aria-hidden="true">
<svg class="train" id="train" viewBox="0 0 74 24"><path d="M3 0h58q9 0 13 13v6q0 3-3 3H3q-3 0-3-3V3q0-3 3-3z" fill="#ffc629"/>
<path d="M6 5h11v8H6zM21 5h11v8H21zM36 5h11v8H36zM54 5h6q5 0 7 8H54z" fill="#0f1b3a"/>
<path d="M0 17h73" stroke="#0f1b3a" stroke-width="1.6"/><g fill="#0f1b3a"><circle cx="13" cy="21" r="3"/><circle cx="25" cy="21" r="3"/>
<circle cx="50" cy="21" r="3"/><circle cx="62" cy="21" r="3"/></g></svg></div></div>"""

TRAIN_JS = """let due=0,span=1,before=0;
function count(){const ms=Math.max(0,due-Date.now()),left=Math.ceil(ms/1000),at=1-Math.min(1,ms/span),t=$('train');
  $('left').textContent=left?'Next update in '+left+' s':'Checking for updates';
  t.classList.toggle('back',at<before);t.style.left='calc((100% - 90px)*'+at+')';before=at}
const wait=(s,full)=>{due=Date.now()+s*1000;span=full*1000;count()};
setInterval(count,250);
const paint=(tile,color)=>{if(!/^[0-9a-f]{6}$/i.test(color||''))return tile;  // dark or light text, whichever reads better
  const [r,g,b]=[0,2,4].map(i=>{const v=parseInt(color.substr(i,2),16)/255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4});
  tile.style.background='#'+color;tile.style.color=.2126*r+.7152*g+.0722*b>.21?'#0f1b3a':'#fff';return tile};
"""


UPDATE_JS = """<script>fetch('/api/version').then(r=>r.json()).then(v=>{if(!v.latest)return;
  const bar=document.createElement('div'),a=document.createElement('a');bar.className='update';a.href=v.url;a.target='_blank';a.rel='noopener noreferrer';
  a.textContent='Get version '+v.latest;bar.append('You are running an older version ('+v.yours+'). ',a);document.body.prepend(bar)}).catch(()=>{});</script>"""


def tabs(current):
    pages = (("/", "Train delays"), ("/commute", "My commute"), ("/trip", "Plan a trip"), ("/predictions", "Predictions"),
             ("/metrics", "Metrics"))
    return '<nav class="tabs">' + "".join(
        f'<a href="{link}"{" aria-current=page" if link == current else ""}>{name}</a>'
        for link, name in pages) + "</nav>"


def finish(page, current):
    """Fill the shared parts into a page."""
    return (page.replace("/*theme*/", CSS).replace("<!--tabs-->", tabs(current))
            .replace("<!--train-->", TRAIN).replace("/*train*/", TRAIN_JS).replace("</body>", UPDATE_JS + "</body>"))
