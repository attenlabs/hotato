"""The app's stylesheet, built from hotato.theme so the app and the HTML
reports share one palette."""

from __future__ import annotations

from hotato.theme import REPORT as _C

# One colour per turn-taking fault (callview: waveform markers, legend, chips),
# apart from the caller (amber) and agent (blue) channel colours of the theme.
FAULT_COLORS = {"talk-over": _C["red"], "missed-interruption": "#a371f7",
                "dead-air": "#39c5cf", "slow-reply": "#db61a2"}

APP_CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:%(bg)s;color:%(cream)s;
 font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
 font-size:15px;line-height:1.5}
.mono,code,pre,textarea.code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
a{color:%(info)s}
a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{
 outline:2px solid %(ember)s;outline-offset:2px}
.skip{position:absolute;left:-999px}.skip:focus{left:8px;top:8px;background:%(card)s;padding:8px;z-index:9}
.wrap{max-width:1040px;margin:0 auto;padding:20px 16px 56px}
header.top{display:flex;flex-wrap:wrap;align-items:center;gap:10px 16px;
 border-bottom:1px solid %(line)s;padding-bottom:14px;margin-bottom:8px}
.brand{display:flex;align-items:center;gap:10px;color:%(cream)s;text-decoration:none;font-weight:700;font-size:20px}
.logo{width:26px;height:26px;border-radius:8px;background:%(ember)s;flex:none}
.grow{flex:1}
nav.main{display:flex;flex-wrap:wrap;gap:4px;margin:0 0 20px;padding:0}
nav.main a{color:%(muted)s;text-decoration:none;padding:8px 12px;border-radius:9px;border:1px solid transparent}
nav.main a[aria-current=page]{color:%(cream)s;background:%(card2)s;border-color:%(line)s}
nav.main a:hover{color:%(cream)s}
h1{font-size:24px;margin:0 0 4px;letter-spacing:-0.01em}
h2{font-size:17px;margin:0 0 10px}
.sub{color:%(muted)s;margin:0 0 18px}
.muted{color:%(muted)s}
.card{background:%(card)s;border:1px solid %(line)s;border-radius:16px;padding:16px 18px;margin-bottom:16px;min-width:0}
.grid{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));margin-bottom:16px}
.stat{background:%(card)s;border:1px solid %(line)s;border-radius:14px;padding:14px 16px}
.stat .k{font-size:12px;color:%(muted)s}
.stat .v{font-size:28px;font-weight:700;line-height:1.2}
.stat .spark{color:%(ember)s;margin-top:6px;display:block;max-width:100%%}
.tablewrap{overflow-x:auto}
table{border-collapse:collapse;width:100%%;font-size:14px}
th,td{text-align:left;padding:8px 12px 8px 0;border-bottom:1px solid %(line)s;vertical-align:top}
th{color:%(muted)s;font-weight:600;font-size:12px;white-space:nowrap}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.chip{display:inline-block;border-radius:999px;padding:1px 10px;font-size:12px;font-weight:600;
 background:%(card2)s;border:1px solid %(line)s;white-space:nowrap}
.chip.pass{background:%(green)s;color:%(on_accent)s;border-color:%(green)s}
.chip.fail{background:%(red)s;color:%(on_accent)s;border-color:%(red)s}
.chip.unknown{background:%(attention)s;color:%(on_accent)s;border-color:%(attention)s}
label{display:block;font-size:13px;color:%(muted)s;margin:10px 0 4px}
input,select,textarea{width:100%%;max-width:100%%;background:%(bg)s;color:%(cream)s;
 border:1px solid %(line)s;border-radius:9px;padding:9px 11px;font:inherit}
textarea.code{min-height:320px;font-size:13px;line-height:1.45}
.inline{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end}
.inline>div{flex:1 1 150px;min-width:0}
.inline label{margin-top:0}
button,.btn{background:%(ember)s;color:%(on_accent)s;border:0;border-radius:9px;padding:9px 16px;
 font:inherit;font-weight:650;cursor:pointer;text-decoration:none;display:inline-block}
button.secondary,.btn.secondary{background:%(card2)s;color:%(cream)s;border:1px solid %(line)s}
button.danger{background:%(red)s}
.err{border:1px solid %(red)s;background:%(red_wash)s;border-radius:10px;padding:10px 12px;margin:0 0 14px}
.ok{border:1px solid %(green)s;border-radius:10px;padding:10px 12px;margin:0 0 14px}
.demo{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;border:1px solid %(ember)s;
 border-radius:10px;padding:10px 12px;margin:0 0 14px}
.secret{word-break:break-all;background:%(bg)s;border:1px dashed %(ember)s;border-radius:10px;padding:10px 12px}
pre{background:%(bg)s;border:1px solid %(line)s;border-radius:10px;padding:10px 12px;overflow-x:auto;margin:6px 0}
.turn{display:flex;gap:10px;padding:6px 0;border-bottom:1px solid %(line)s}
.turn .who{flex:0 0 64px;font-size:12px;font-weight:700}
.turn.caller .who{color:%(caller)s}.turn.agent .who{color:%(agent)s}
.turn .t{flex:0 0 52px;color:%(muted)s;font-size:12px}
.turn .txt{flex:1;min-width:0;overflow-wrap:anywhere}
.auth{max-width:420px;margin:8vh auto 0;padding:0 16px}
.conn{border-top:1px solid %(line)s;padding:10px 0}
.kv{display:grid;grid-template-columns:max-content 1fr;gap:4px 16px;margin:0 0 12px}
.kv dt{color:%(muted)s}.kv dd{margin:0;overflow-wrap:anywhere}
.nm{margin:0}.fit{flex:0 0 auto!important}.di{display:inline}.stat .v.sm{font-size:17px}.h3{font-size:14px}
input.auto{width:auto}
.pager{display:flex;gap:10px;align-items:center;margin-top:12px}
details>summary{cursor:pointer;padding:6px 0}
.meter{padding:6px 0 10px}
progress{width:100%%;height:12px;border:1px solid %(line)s;border-radius:999px;overflow:hidden;
 background:%(bg)s;-webkit-appearance:none;appearance:none}
progress::-webkit-progress-bar{background:%(bg)s}
progress::-webkit-progress-value{background:%(ember)s}
progress::-moz-progress-bar{background:%(ember)s}
ul.plain{list-style:none;padding:0;margin:8px 0 12px}ul.plain li{padding:2px 0}
.chip.passed,.chip.done{background:%(green)s;color:%(on_accent)s;border-color:%(green)s}
.chip.failed,.chip.error{background:%(red)s;color:%(on_accent)s;border-color:%(red)s}
.chip.blocked{background:%(attention)s;color:%(on_accent)s;border-color:%(attention)s}
.chip.running{border-color:%(ember)s;color:%(ember)s}
fieldset.card{display:block;width:100%%}fieldset legend{padding:0 4px}
.checks label{display:flex;gap:10px;align-items:flex-start;color:%(cream)s;font-size:14px;margin:8px 0}
.checks input{width:auto;flex:none;margin-top:4px}
.tl{overflow-x:auto}.tl svg{max-width:100%%;height:auto}.tl svg.tl-svg{width:100%%;min-width:520px}
.why{font-size:13px;color:%(cream)s;margin-top:2px}.verdict .why{font-size:15px;font-weight:600}
.chip.completed{background:%(card2)s;color:%(cream)s;border-color:%(muted)s}
.chip.sev-critical{background:%(red)s;color:%(on_accent)s;border-color:%(red)s}
.chip.sev-warning{background:%(attention)s;color:%(on_accent)s;border-color:%(attention)s}
.actions{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.pin{border-color:%(ember)s}
.feed{list-style:none;padding:0;margin:0}.feed li{display:flex;flex-wrap:wrap;gap:4px 12px;align-items:baseline;
 padding:8px 0;border-bottom:1px solid %(line)s}.feed li:last-child{border-bottom:0}.feed .d{flex:1 1 260px;min-width:0}
audio{width:100%%}
@media (max-width:560px){.turn{flex-wrap:wrap}.turn .who,.turn .t{flex:0 0 auto}}
@media print{body{background:%(paper)s;color:%(paper_ink)s}.card,.stat{background:%(paper)s;border-color:%(paper_line)s}}
""" % _C

APP_JS = """
// The page runtime. In-place navigation (the shell section at the end) swaps
// <main> without reloading the document, so code that wires up the content of
// a page registers with hotato.onPage(fn): fn(root) runs for the page loaded
// first and again for each page swapped in, with root = that page's <main>.
// Listeners belong on root (it is replaced on the next navigation, so they go
// with it); listeners on document are for the shell and run once. A field's
// own script (static/fN.js) does the same.
window.hotato = window.hotato || {};
(function (h) {
  var pages = [];
  h.root = function () { return document.getElementById('main') || document.body; };
  h.onPage = function (fn) {
    pages.push(fn);
    try { fn(h.root()); } catch (err) { if (window.console) console.error(err); }
  };
  h.reload = function () { location.reload(); };   // the shell reloads just <main>
  h.runPage = function (root) {
    pages.forEach(function (fn) {
      try { fn(root); } catch (err) { if (window.console) console.error(err); }
    });
  };
})(window.hotato);
document.addEventListener('click', function (e) {
  var c = e.target.closest('[data-copy]');
  if (c) {
    var src = document.getElementById(c.getAttribute('data-copy'));
    if (src && navigator.clipboard) {
      navigator.clipboard.writeText(src.textContent).then(function () {
        var was = c.textContent; c.textContent = 'Copied';
        setTimeout(function () { c.textContent = was; }, 1500);
      });
    }
    return;
  }
  var b = e.target.closest('[data-fill]');
  if (!b) return;
  var t = document.getElementById(b.getAttribute('data-fill'));
  var src = document.getElementById(b.getAttribute('data-from'));
  if (t && src) { t.value = src.textContent; t.focus(); }
});
hotato.onPage(function (root) {
  // Run detail: poll the status JSON while calls are queued or running.
  var live = root.querySelector('[data-poll]');
  if (!live) return;
  var url = live.getAttribute('data-poll');
  var ran = {passed: 1, failed: 1, completed: 1, error: 1};
  function dur(x) {  // mirrors deps.fmt_dur
    var s = Math.round(x);
    return s >= 60 ? Math.floor(s / 60) + 'm ' + ('0' + (s % 60)).slice(-2) + 's' : s + 's';
  }
  function tick() {
    if (!live.isConnected) return;     // the page was navigated away from
    fetch(url, {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) {
        if (!live.isConnected) return;
        d.cases.forEach(function (c) {
          var el = document.getElementById('st-' + c.id);
          if (el && el.textContent !== c.status) { el.textContent = c.status; el.className = 'chip ' + c.status; }
          var len = document.getElementById('len-' + c.id);
          if (len && ran[c.status] && c.seconds != null) len.textContent = dur(c.seconds);
        });
        var p = document.getElementById('run-progress');
        if (p) p.textContent = d.finished + ' of ' + d.n_cases + ' calls finished';
        var s = document.getElementById('run-status');
        if (s) { s.textContent = d.status; s.className = 'chip ' + d.status; }
        if (d.status === 'queued' || d.status === 'running') setTimeout(tick, 2000);
        else hotato.reload();
      })
      .catch(function () { setTimeout(tick, 5000); });
  }
  setTimeout(tick, 2000);
});
"""

# ------------------------------------------------- call list and call page
# (callview.py, comments.py, testset.py): page head, filters, tags, the
# waveform player, transcript sync, comments.

APP_CSS += """
.pagehead{display:flex;flex-wrap:wrap;align-items:flex-start;gap:10px 16px;margin-bottom:12px}
.pagehead h1{margin-bottom:2px}.pagehead .sub{margin-bottom:6px}
.callmeta{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center}
.small{font-size:12.5px}
.vh{position:absolute!important;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.filters .search{margin-bottom:10px}.filters .search label{margin-top:0}
.filters .inline>div{flex:1 1 130px}
.bulkbar{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;margin:0 0 10px}
table.calls td.sel,table.calls th.sel{width:28px}
.chip.tag{background:%(bg)s;color:%(cream)s;text-decoration:none}
.chip.unscored{background:%(card2)s;color:%(muted)s}
.chip .x{background:none;border:0;color:%(muted)s;padding:0 0 0 4px;font-weight:700;cursor:pointer}
.chip .x:hover{color:%(cream)s}
.tagrow{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:0 0 14px}
.tagadd{display:flex;gap:6px;align-items:center}.tagadd input{width:150px;padding:4px 9px}
.tagadd button{padding:4px 12px}
.pinform{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.pinform select{padding:8px 10px}
select.auto{width:auto}
button.link{background:none;border:0;color:%(info)s;padding:0;font:inherit;font-weight:400;
 text-decoration:underline;cursor:pointer}
.player audio{margin-top:8px}
svg.wave{width:100%%;min-width:520px;height:auto;cursor:pointer}
svg.wave .mk:focus{outline:none}svg.wave .mk:focus line,svg.wave .mk:hover line{stroke-width:4}
.cols{display:grid;gap:0 16px;grid-template-columns:minmax(0,3fr) minmax(0,2fr)}
@media (max-width:800px){.cols{grid-template-columns:minmax(0,1fr)}}
.stat.inset{background:%(bg)s;margin-bottom:12px}
ul.evals{list-style:none;padding:0;margin:0}ul.evals li{padding:8px 0;border-bottom:1px solid %(line)s}
ul.evals li:last-child{border-bottom:0}.ename{font-weight:650;margin:0 6px}
ol.transcript{list-style:none;padding:0;margin:0;max-height:420px;overflow-y:auto;position:relative}
.tl svg line.ph{stroke:%(cream)s}
.tline{display:flex;gap:10px;padding:6px 8px;border-left:3px solid transparent;border-radius:6px;cursor:pointer}
.tline:hover{background:%(card2)s}.tline.now{background:%(card2)s;border-left-color:%(ember)s}
.tline .who{flex:0 0 52px;font-size:12px;font-weight:700}.tline.caller .who{color:%(caller)s}
.tline.agent .who{color:%(agent)s}.tline .t{flex:0 0 52px;color:%(muted)s;font-size:12px}
.tline .txt{flex:1;min-width:0;overflow-wrap:anywhere}
ol.comments{list-style:none;padding:0;margin:0 0 12px}
.comment{padding:10px 0;border-bottom:1px solid %(line)s}.comment:last-child{border-bottom:0}
.chead{display:flex;flex-wrap:wrap;gap:4px 10px;align-items:baseline}
.cbody{margin:4px 0 6px;white-space:pre-wrap;overflow-wrap:anywhere}
.cform textarea{min-height:80px}
""" % _C

APP_JS += """
hotato.onPage(function (root) {
  // Call page: one playhead on the waveform and the turn timeline, seek from
  // a marker, a transcript line, a comment or the waveform, and the
  // transcript line under the playhead highlighted.
  var audio = root.querySelector('#call-audio');
  var view = root.querySelector('[data-callview]');
  function num(el, k) { return parseFloat(el.getAttribute(k)) || 0; }
  var dur = view ? num(view, 'data-dur') : 0;
  var x0 = view ? num(view, 'data-x0') : 0, pw = view ? num(view, 'data-pw') : 0;
  var vw = view ? num(view, 'data-vw') : 0;
  var heads = [].slice.call(root.querySelectorAll('svg.wave line.ph'));
  var tl = root.querySelector('[data-playhead] svg');
  if (tl && dur) {
    var holder = tl.parentNode, ln = document.createElementNS('http://www.w3.org/2000/svg', 'line');
    ln.setAttribute('class', 'ph');
    ln.setAttribute('y1', holder.getAttribute('data-y1'));
    ln.setAttribute('y2', holder.getAttribute('data-y2'));
    ln.setAttribute('stroke-width', '2');
    ln.setAttribute('visibility', 'hidden');
    tl.appendChild(ln); heads.push(ln);
  }
  var lines = [].slice.call(root.querySelectorAll('.tline[data-t]'));
  var list = root.querySelector('ol.transcript');
  var current = null;
  function seek(t) {
    if (!audio || isNaN(t)) return;
    audio.currentTime = Math.max(0, t);
    var p = audio.play(); if (p && p.catch) p.catch(function () {});
  }
  function paint() {
    if (!audio) return;
    var t = audio.currentTime;
    if (dur) {
      var x = String(x0 + Math.min(Math.max(t, 0), dur) / dur * pw);
      heads.forEach(function (h) {
        h.setAttribute('x1', x); h.setAttribute('x2', x); h.setAttribute('visibility', 'visible');
      });
    }
    var now = null;
    for (var i = 0; i < lines.length; i++) {
      if (parseFloat(lines[i].getAttribute('data-t')) <= t + 0.05) now = lines[i]; else break;
    }
    if (now !== current) {
      if (current) { current.classList.remove('now'); current.removeAttribute('aria-current'); }
      if (now) {
        now.classList.add('now'); now.setAttribute('aria-current', 'true');
        if (list && (now.offsetTop < list.scrollTop ||
            now.offsetTop + now.offsetHeight > list.scrollTop + list.clientHeight)) {
          list.scrollTop = now.offsetTop - 8;
        }
      }
      current = now;
    }
  }
  if (audio) { audio.addEventListener('timeupdate', paint); audio.addEventListener('seeked', paint); }
  root.addEventListener('click', function (e) {
    var s = e.target.closest('[data-seek]');
    if (s) { e.preventDefault(); seek(parseFloat(s.getAttribute('data-seek'))); return; }
    var w = e.target.closest('svg.wave');
    if (w && dur && vw) {
      var r = w.getBoundingClientRect();
      var t = ((e.clientX - r.left) / r.width * vw - x0) / pw * dur;
      if (t >= 0 && t <= dur) seek(t);
      return;
    }
    var n = e.target.closest('[data-now-into]');
    if (n && audio) {
      var inp = root.querySelector('#' + n.getAttribute('data-now-into'));
      if (inp) { inp.value = audio.currentTime.toFixed(2); inp.focus(); }
    }
  });
  root.addEventListener('keydown', function (e) {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    var s = e.target.closest('[data-seek][role=button]');
    if (s) { e.preventDefault(); seek(parseFloat(s.getAttribute('data-seek'))); }
  });
  // Call list: select every row, and no bulk submit with nothing selected.
  root.addEventListener('change', function (e) {
    var all = e.target.closest('[data-check-all]');
    if (!all) return;
    var name = all.getAttribute('data-check-all');
    [].slice.call(root.querySelectorAll('input[type=checkbox][name="' + name + '"]'))
      .forEach(function (b) { b.checked = all.checked; });
  });
  root.addEventListener('submit', function (e) {
    var btn = e.target.querySelector('[data-needs-checked]');
    if (!btn) return;
    var name = btn.getAttribute('data-needs-checked');
    if (!e.target.querySelector('input[name="' + name + '"]:checked')) e.preventDefault();
  });
});
"""

# ------------------------------------------- calls list and call page, timing
# (callview.py): the timing columns, sortable headers with a sticky first
# column, the four fault colours (callview.FAULT_COLORS), the reply-time tiles,
# the fault rows and the loading note.

APP_CSS += """
.wrap.wide{max-width:1240px}
@media (max-width:560px){nav.main{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:thin}
 nav.main a{white-space:nowrap}}
.callsview{padding:0;overflow-x:auto}
table.calls{min-width:980px}
table.calls th,table.calls td{padding:9px 9px;white-space:nowrap}
table.calls td.faults{white-space:normal;min-width:150px}table.calls td.faults .chip{margin:1px 0}
table.calls td.agent{max-width:170px;overflow:hidden;text-overflow:ellipsis}
table.calls th.num{white-space:normal;max-width:96px;vertical-align:bottom;line-height:1.25}
table.calls th{vertical-align:bottom}
table.calls td.zero{color:%(muted)s}
.filters .inline>div.date{flex-basis:160px}
.swipe{display:none;margin:0 0 6px}
@media (max-width:700px){.swipe{display:block}}
table.calls td:last-child,table.calls th:last-child{padding-right:14px}
table.calls .first{position:sticky;left:0;z-index:1;background:%(card)s;
 box-shadow:1px 0 0 %(line)s;padding-left:14px}
table.calls thead th{position:sticky;top:0;background:%(card)s}
table.calls thead th.first{z-index:2}
table.calls tbody tr:hover td{background:%(card2)s}
table.calls td.hot{color:%(cream)s;font-weight:700}
table.calls td.num.hot::before{content:"";display:inline-block;width:6px;height:6px;border-radius:50%%;
 background:%(attention)s;margin-right:6px;vertical-align:middle}
.sorter{background:none;border:0;padding:0;color:inherit;font:inherit;font-weight:600;cursor:pointer;
 text-decoration:none;display:inline-flex;align-items:center;gap:4px}
.sorter::after{content:"\\2195";opacity:.45;font-size:11px}
th[aria-sort=ascending] .sorter::after{content:"\\2191";opacity:1;color:%(ember)s}
th[aria-sort=descending] .sorter::after{content:"\\2193";opacity:1;color:%(ember)s}
th[aria-sort=ascending],th[aria-sort=descending]{color:%(cream)s}
input.sel{margin:0 6px 0 0;vertical-align:middle}
details.defs{margin:4px 0 12px}details.defs .kv{margin-top:6px;font-size:13.5px}
.empty h2{margin-bottom:6px}
.loading{margin:0 0 10px}
[data-loading-target].busy{opacity:.45;pointer-events:none;transition:opacity .15s}
.chip.fault{background:transparent}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%%;margin-right:7px;flex:none;
 vertical-align:baseline}
ul.legend{list-style:none;display:flex;flex-wrap:wrap;gap:4px 16px;padding:0;margin:0 0 6px;
 font-size:13px;color:%(muted)s}
ul.legend li{display:flex;align-items:center}
.swatch.dashed{display:inline-block;width:18px;height:0;border-top:2px dashed %(muted)s;margin-right:7px}
.replies{display:grid;gap:10px;grid-template-columns:repeat(3,minmax(0,1fr));margin-bottom:8px}
.replies .stat{margin:0;cursor:help}.replies .stat .v{font-size:24px}
.replies .stat.hot .v{color:%(attention)s}
.def{display:inline-block;width:15px;height:15px;line-height:15px;border-radius:50%%;text-align:center;
 font-size:10px;font-weight:700;border:1px solid %(muted)s;color:%(muted)s;margin-left:3px}
ul.facts{list-style:none;padding:0;margin:8px 0 0}
li.fact{padding:9px 0;border-bottom:1px solid %(line)s}li.fact:last-child{border-bottom:0}
li.fact .ename{margin:0 8px 0 0;cursor:help}li.fact .chip{margin-right:8px}
table.events td{vertical-align:top}table.events td.num{white-space:nowrap}
table.events td .small{overflow-wrap:anywhere;white-space:normal}
@media (max-width:560px){svg.wave{min-width:720px}}
.regression{border-color:%(ember)s}
@media (max-width:560px){.replies .stat{padding:10px}.replies .stat .v{font-size:19px}
 .pagehead .actions,.pinform{width:100%%}.pinform button,.pinform select{flex:1 1 auto}}
""" % _C
for _k, _col in FAULT_COLORS.items():
    APP_CSS += (".dot.f-%(k)s{background:%(c)s}.chip.fault.f-%(k)s{border-color:%(c)s;color:%(c)s}"
                ".chip.fault.f-%(k)s.crit{background:%(c)s;color:%(on)s}\n"
                % {"k": _k, "c": _col, "on": _C["on_accent"]})

APP_JS += """
hotato.onPage(function (root) {
  // Calls list: a header sorts the rows shown (unless the server sorts the
  // whole match: then the header is a link), empty values last; and a
  // loading note while a filter or a sort link loads.
  var table = root.querySelector('table[data-sortable]');
  if (table) {
    var body = table.tBodies[0];
    table.addEventListener('click', function (e) {
      var b = e.target.closest('button[data-sort-key]');
      if (!b) return;
      var key = b.getAttribute('data-sort-key'), th = b.closest('th');
      var was = th.getAttribute('aria-sort');
      var desc = was === 'none' ? key !== 'agent' : was === 'ascending';
      [].slice.call(table.querySelectorAll('th[aria-sort]')).forEach(function (h) {
        h.setAttribute('aria-sort', 'none');
      });
      th.setAttribute('aria-sort', desc ? 'descending' : 'ascending');
      var rows = [].slice.call(body.rows);
      function val(r) {
        var cell = r.hasAttribute('data-v-' + key) ? r : r.querySelector('[data-v-' + key + ']');
        var raw = cell ? cell.getAttribute('data-v-' + key) : '';
        if (raw === '') return null;
        var n = parseFloat(raw);
        return isNaN(n) ? raw.toLowerCase() : n;
      }
      rows.sort(function (a, b2) {
        var x = val(a), y = val(b2);
        if (x === null && y === null) return 0;
        if (x === null) return 1;
        if (y === null) return -1;
        var c = x < y ? -1 : x > y ? 1 : 0;
        return desc ? -c : c;
      });
      rows.forEach(function (r) { body.appendChild(r); });
    });
  }
  function busy() {
    var t = root.querySelector('[data-loading-target]');
    var n = root.querySelector('[data-loading-note]');
    if (t) { t.classList.add('busy'); t.setAttribute('aria-busy', 'true'); }
    if (n) n.hidden = false;
  }
  root.addEventListener('submit', function (e) {
    if (e.target.matches('[data-loading-form]')) busy();
  });
  root.addEventListener('click', function (e) {
    var a = e.target.closest('a[data-loading-link]');
    if (a && !e.metaKey && !e.ctrlKey && !e.shiftKey) busy();
  });
  if (!hotato.pageshowBound) { hotato.pageshowBound = true; window.addEventListener('pageshow', function () {
    var t = document.querySelector('[data-loading-target]');
    var n = document.querySelector('[data-loading-note]');
    if (t) { t.classList.remove('busy'); t.removeAttribute('aria-busy'); }
    if (n) n.hidden = true;
  }); }
});
"""

# ------------------------------------------------------------ background jobs
# (jobs.py): a page sent back with a running job polls its status document and
# reloads once the job finishes.

APP_CSS += """
.chip.skipped{background:%(card2)s;color:%(cream)s;border-color:%(muted)s}
""" % _C

APP_JS += """
hotato.onPage(function (root) {
  var live = root.querySelector('[data-job]');
  if (!live) return;
  var url = live.getAttribute('data-job');
  function tick() {
    if (!live.isConnected) return;
    fetch(url, {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) {
        var p = live.querySelector('[data-job-progress]');
        if (p && d.total) p.textContent = d.done + ' of ' + d.total;
        var s = live.querySelector('[data-job-status]');
        if (s) s.textContent = d.status;
        if (d.status === 'queued' || d.status === 'running') setTimeout(tick, 2000);
        else hotato.reload();
      })
      .catch(function () { setTimeout(tick, 5000); });
  }
  setTimeout(tick, 1500);
});
"""

# --------------------------------------------------------- the app shell
# (base.html, nav.py): the grouped sidebar beside the page, the header's
# project, agent and help menus, and the Menu button that opens the sidebar
# on a narrow screen. Also the error page and the loading skeleton.

APP_CSS += """
.wrap.app{max-width:1320px}
.wrap.app.wide{max-width:1480px}
.shell{display:grid;grid-template-columns:196px minmax(0,1fr);gap:28px;align-items:start}
.shell>nav.main{display:flex;flex-direction:column;gap:14px;margin:0;position:sticky;top:12px;
 max-height:calc(100vh - 24px);overflow-y:auto;padding:4px 0 12px}
.shell>nav.main .grp{display:flex;flex-direction:column;gap:1px}
.shell>nav.main .navh{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;
 color:%(muted)s;padding:0 12px 4px}
.shell>nav.main a{padding:6px 12px}
.menubtn{display:none}
details.hmenu{position:relative}
details.hmenu>summary{list-style:none;padding:6px 10px;border:1px solid %(line)s;border-radius:9px;
 background:%(card)s}
details.hmenu>summary::-webkit-details-marker{display:none}
details.hmenu>summary::after{content:" \\25BE";color:%(muted)s}
details.hmenu[open]>summary{border-color:%(muted)s}
details.hmenu .menu{position:absolute;z-index:20;top:calc(100%% + 6px);left:0;min-width:220px;max-width:320px;
 max-height:60vh;overflow-y:auto;background:%(card)s;border:1px solid %(line)s;border-radius:12px;
 padding:6px;box-shadow:0 10px 30px rgba(0,0,0,.45);display:flex;flex-direction:column}
details.hmenu.right .menu{left:auto;right:0}
details.hmenu .menu a{color:%(cream)s;text-decoration:none;padding:7px 10px;border-radius:8px;overflow-wrap:anywhere}
details.hmenu .menu a:hover,details.hmenu .menu a.on{background:%(card2)s}
.errpage{max-width:560px;margin:8vh auto;text-align:center;padding:28px 24px}
.errpage .errcode{font-size:13px;color:%(ember)s;margin:0 0 6px;font-weight:700}
.errpage h1{margin-bottom:16px}.errpage h1::first-letter{text-transform:uppercase}
.skeleton{position:relative;overflow:hidden;background:%(card2)s;border-radius:8px;min-height:14px;color:transparent}
.skeleton::after{content:"";position:absolute;inset:0;transform:translateX(-100%%);
 background:linear-gradient(90deg,transparent,rgba(255,255,255,.06),transparent);animation:sk 1.4s infinite}
@keyframes sk{to{transform:translateX(100%%)}}
@media (prefers-reduced-motion:reduce){.skeleton::after{animation:none}}
@media (max-width:860px){
 .shell{grid-template-columns:minmax(0,1fr);gap:0}
 .menubtn{display:inline-block;padding:6px 12px}
 .shell>nav.main{display:none;position:static;max-height:none;border:1px solid %(line)s;border-radius:12px;
  background:%(card)s;padding:10px 4px;margin:0 0 16px}
 .shell>nav.main.open{display:flex}
 header.top{gap:8px 10px}
 details.hmenu .menu{max-width:calc(100vw - 32px)}
}
@media print{.shell>nav.main,.menubtn,details.hmenu{display:none}.shell{display:block}}
""" % _C

APP_JS += """
(function () {
  // The Menu button opens and closes the sidebar on a narrow screen.
  var btn = document.querySelector('[data-nav-toggle]');
  var nav = document.getElementById('sidenav');
  if (btn && nav) {
    btn.addEventListener('click', function () {
      var open = nav.classList.toggle('open');
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
  }
  // A header menu closes on a click outside it, on Escape, and when another opens.
  var menus = document.querySelectorAll('details[data-menu]');
  function closeAll(except) {
    menus.forEach(function (d) { if (d !== except) d.removeAttribute('open'); });
  }
  menus.forEach(function (d) {
    d.addEventListener('toggle', function () { if (d.open) closeAll(d); });
  });
  document.addEventListener('click', function (e) {
    if (!e.target.closest('details[data-menu]')) closeAll(null);
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') closeAll(null);
  });
})();
"""

# ---------------------------------------------------------- settings sections
# (settings.html, settingsroutes.SECTIONS): the section menu beside the cards.

APP_CSS += """
.settings{display:grid;grid-template-columns:170px minmax(0,1fr);gap:20px;align-items:start}
.secmenu{display:flex;flex-direction:column;gap:2px;position:sticky;top:12px}
.secmenu a{color:%(muted)s;text-decoration:none;padding:6px 10px;border-radius:8px}
.secmenu a:hover{color:%(cream)s;background:%(card2)s}
.secs>section{scroll-margin-top:12px}
@media (max-width:860px){.settings{grid-template-columns:minmax(0,1fr)}
 .secmenu{position:static;flex-direction:row;flex-wrap:wrap}}
""" % _C

# ------------------------------------------- one application: the shell
# (base.html, _shell_overlays.html, deps.PARTIAL_HEADER). Inside a project the
# header and sidebar stay put: a link or a GET form under /p/<project>/ fetches
# only the next page's <main> (the server renders just that block for a request
# with the X-Hotato-Partial header) and swaps it in, with the address bar, the
# title, the current sidebar entry and Back/Forward kept. Anything else (another
# project, an organisation page, a download, a link with data-full, a POST form
# without data-partial) is an ordinary page load, and every URL still answers a
# full page on its own. Also the shell's primitives the pages reuse: a side
# drawer (data-drawer links, hotato.drawer), a modal (data-modal links,
# hotato.modal), toasts (hotato.toast, or a page's toast= context), the command
# palette (Ctrl K / Cmd K; hotato.palette.register adds results) and the
# loading bar and dimmed page while the next page loads.

APP_CSS += """
.palbtn{padding:6px 10px}.palbtn kbd{font:inherit;font-size:11px;color:%(muted)s;border:1px solid %(line)s;
 border-radius:5px;padding:0 5px;margin-left:6px}
.navbar-progress{position:fixed;top:0;left:0;height:3px;width:0;background:%(ember)s;z-index:60;
 transition:width 8s cubic-bezier(.1,.7,.2,1),opacity .2s}
.navbar-progress.run{width:85%%}.navbar-progress.done{width:100%%;opacity:0;transition:width .15s,opacity .25s .1s}
#main{outline:none;transition:opacity .12s}
#main.is-loading{opacity:.55;pointer-events:none}
.drawer{position:fixed;top:0;right:0;bottom:0;width:min(560px,100vw);z-index:40;background:%(card)s;
 border-left:1px solid %(line)s;box-shadow:-12px 0 32px rgba(0,0,0,.45);display:flex;flex-direction:column;
 transform:translateX(100%%);transition:transform .18s ease-out}
.drawer.open{transform:none}.drawer[hidden]{display:none}
.drawer-head{display:flex;align-items:center;gap:10px;padding:12px 16px;border-bottom:1px solid %(line)s}
.drawer-body{overflow-y:auto;padding:16px;flex:1}
dialog.modal,dialog.palette{background:%(card)s;color:%(cream)s;border:1px solid %(line)s;border-radius:14px;
 padding:0;width:min(640px,calc(100vw - 24px));max-height:calc(100vh - 48px)}
dialog.modal::backdrop,dialog.palette::backdrop{background:rgba(0,0,0,.55)}
.modal-body{padding:16px;overflow-y:auto;max-height:calc(100vh - 140px)}
dialog.palette{margin-top:12vh;padding:10px}
dialog.palette input{font-size:16px}
.palette-list{list-style:none;margin:8px 0 0;padding:0;max-height:50vh;overflow-y:auto}
.palette-list li{display:flex;gap:10px;align-items:baseline;padding:8px 10px;border-radius:8px;cursor:pointer}
.palette-list li .hint{margin-left:auto;color:%(muted)s;font-size:12px}
.palette-list li[aria-selected=true]{background:%(card2)s;outline:1px solid %(line)s}
.palette-foot{margin:8px 4px 2px}
.toasts{position:fixed;right:16px;bottom:16px;z-index:70;display:flex;flex-direction:column;gap:8px;
 max-width:min(380px,calc(100vw - 32px))}
.toast{background:%(card2)s;border:1px solid %(line)s;border-left:4px solid %(green)s;border-radius:10px;
 padding:10px 14px;box-shadow:0 8px 24px rgba(0,0,0,.4);transition:opacity .25s,transform .25s}
.toast.error{border-left-color:%(red)s}.toast.out{opacity:0;transform:translateY(6px)}
@media (max-width:860px){.palbtn kbd{display:none}}
@media (prefers-reduced-motion:reduce){.drawer,.navbar-progress,#main,.toast{transition:none}}
""" % _C

APP_JS += r"""
(function (h) {
  var first = document.getElementById('main');
  var toasts = document.getElementById('toasts');
  h.toast = function (text, kind) {
    if (!toasts || !text) return;
    var el = document.createElement('div');
    el.className = 'toast' + (kind ? ' ' + kind : '');
    el.textContent = text;
    toasts.appendChild(el);
    setTimeout(function () {
      el.classList.add('out');
      setTimeout(function () { el.remove(); }, 300);
    }, 4500);
  };
  function pageToast(root) {
    var t = root && root.getAttribute && root.getAttribute('data-toast');
    if (t) h.toast(t);
  }
  pageToast(first);
  var shell = first && first.getAttribute('data-shell');
  if (!shell || !window.fetch || !window.history.pushState) return;   // outside a project

  var HEADER = 'X-Hotato-Partial';
  var bar = document.getElementById('nav-progress');
  var wrap = document.querySelector('.wrap');
  var sidenav = document.getElementById('sidenav');
  var wrapExtra = (first.getAttribute('data-wrap') || '').split(/\s+/).filter(Boolean);
  var current = location.pathname + location.search;
  var ctl = null, seq = 0;
  var FILE = /\.(json|csv|wav|mp3|zip|yaml|yml|pdf|txt|eml|xml|png|svg)$/i;
  var RAW = /\/(audio|trace|upload)$/;

  function inShell(url) {
    return url.origin === location.origin && url.pathname.indexOf('/p/' + shell + '/') === 0 &&
      !FILE.test(url.pathname) && !RAW.test(url.pathname);
  }
  h.inShell = function (href) { return inShell(new URL(href, location.href)); };

  function busy(on) {
    var m = h.root();
    if (on) {
      m.setAttribute('aria-busy', 'true');
      m.classList.add('is-loading');
      if (bar) {
        bar.hidden = false; bar.classList.remove('done');
        void bar.offsetWidth; bar.classList.add('run');
      }
    } else {
      m.removeAttribute('aria-busy');
      m.classList.remove('is-loading');
      if (bar) {
        bar.classList.add('done');
        setTimeout(function () { bar.hidden = true; bar.classList.remove('run', 'done'); }, 300);
      }
    }
  }
  h.busy = busy;

  // GET (or POST) a URL as a partial; resolves {res, main}: main is the
  // response's <main> element, or null when the answer is not an HTML page.
  function fetchPartial(href, opts) {
    opts = opts || {};
    var headers = {Accept: 'text/html'};
    headers[HEADER] = '1';
    return fetch(href, {method: opts.method || 'GET', body: opts.body, credentials: 'same-origin',
                        headers: headers, signal: opts.signal})
      .then(function (res) {
        var ct = res.headers.get('content-type') || '';
        if (ct.indexOf('text/html') < 0) return {res: res, main: null};
        return res.text().then(function (text) {
          var doc = new DOMParser().parseFromString(text, 'text/html');
          return {res: res, main: doc.getElementById('main')};
        });
      });
  }
  h.fetchPartial = fetchPartial;

  function markNav(section) {
    if (!sidenav) return;
    // a project entry's key is its path segment under /p/<id>/ (empty: overview)
    [].slice.call(sidenav.querySelectorAll('a[href^="/p/"]')).forEach(function (a) {
      var key = a.pathname.split('/')[3] || 'overview';
      if (section && key === section) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    });
  }

  function swap(m, url, o) {
    var old = h.root();
    var fresh = document.importNode(m, true);
    old.replaceWith(fresh);
    document.title = fresh.getAttribute('data-title') || document.title;
    if (wrap) {
      wrapExtra.forEach(function (c) { wrap.classList.remove(c); });
      wrapExtra = (fresh.getAttribute('data-wrap') || '').split(/\s+/).filter(Boolean);
      wrapExtra.forEach(function (c) { wrap.classList.add(c); });
    }
    markNav(fresh.getAttribute('data-section'));
    if (o.push) history.pushState({hotato: 1}, '', url.href);
    else if (o.replace) history.replaceState({hotato: 1}, '', url.href);
    current = url.pathname + url.search;
    if (sidenav) sidenav.classList.remove('open');
    [].slice.call(document.querySelectorAll('details[data-menu][open]')).forEach(function (d) {
      d.removeAttribute('open');
    });
    var target = url.hash && document.getElementById(decodeURIComponent(url.hash.slice(1)));
    if (target) target.scrollIntoView();
    else if (o.push) window.scrollTo(0, 0);
    if (o.push) fresh.focus({preventScroll: true});
    busy(false);
    h.runPage(fresh);
    pageToast(fresh);
    document.dispatchEvent(new CustomEvent('hotato:page', {detail: {root: fresh, url: url.href}}));
  }

  // Open href in place: o.push (default true) adds a history entry; o.method
  // and o.body send a form.
  h.navigate = function (href, o) {
    o = o || {};
    var push = o.push !== false;
    var url = new URL(href, location.href);
    if (!inShell(url)) { location.assign(url.href); return; }
    if (ctl) ctl.abort();
    ctl = window.AbortController ? new AbortController() : null;
    var mine = ++seq;
    busy(true);
    fetchPartial(url.href, {method: o.method, body: o.body, signal: ctl && ctl.signal})
      .then(function (r) {
        if (mine !== seq) return;
        var final = new URL(r.res.url || url.href);
        if (url.hash && !final.hash) final.hash = url.hash;
        if (!r.main || r.main.getAttribute('data-shell') !== shell) {
          location.assign(final.href);         // not a page of this project's shell
          return;
        }
        var posted = (o.method || 'GET').toUpperCase() !== 'GET';
        swap(r.main, final, {push: push && (!posted || r.res.redirected),
                             replace: !push || (posted && !r.res.redirected)});
      })
      .catch(function (err) {
        if (err && err.name === 'AbortError') return;
        location.assign(url.href);
      });
  };
  h.reload = function () { h.navigate(location.href, {push: false}); };

  history.replaceState({hotato: 1}, '', location.href);
  window.addEventListener('popstate', function () {
    if (location.pathname + location.search === current) return;   // a hash change only
    h.navigate(location.href, {push: false});
  });

  document.addEventListener('click', function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var a = e.target.closest('a[href]');
    if (!a) return;
    if (a.hasAttribute('data-drawer') || a.hasAttribute('data-modal')) return;
    if ((a.target && a.target !== '_self') || a.hasAttribute('download') || a.hasAttribute('data-full')) return;
    var url = new URL(a.href, location.href);
    if (url.pathname + url.search === location.pathname + location.search && url.hash) return;
    if (!inShell(url)) return;
    e.preventDefault();
    h.navigate(url.href);
  });

  document.addEventListener('submit', function (e) {
    if (e.defaultPrevented) return;
    var f = e.target;
    if (f.hasAttribute('data-full') || f.closest('#drawer, #modal')) return;
    var method = (f.getAttribute('method') || 'get').toLowerCase();
    var url = new URL(f.getAttribute('action') || location.href, location.href);
    if (!inShell(url)) return;
    var fd = new FormData(f);
    if (e.submitter && e.submitter.name) fd.append(e.submitter.name, e.submitter.value);
    if (method === 'get') {
      e.preventDefault();
      url.search = new URLSearchParams(fd).toString();
      h.navigate(url.href);
    } else if (f.hasAttribute('data-partial') && !f.querySelector('input[type=file]')) {
      e.preventDefault();
      [].slice.call(f.querySelectorAll('button[type=submit], button:not([type])')).forEach(function (b) {
        b.disabled = true; b.setAttribute('aria-busy', 'true');
      });
      h.navigate(url.href, {method: 'POST', body: new URLSearchParams(fd)});
    }
  });

  // ------------------------------------------------- drawer and modal
  function loadInto(href, body, title, done) {
    var box = document.createElement('div');
    box.className = 'skeleton';
    box.textContent = 'Loading';
    body.replaceChildren(box);
    fetchPartial(href).then(function (r) {
      if (!r.main) { location.assign(href); return; }
      var fresh = document.createElement('div');
      [].slice.call(document.importNode(r.main, true).childNodes).forEach(function (n) {
        fresh.appendChild(n);
      });
      body.replaceChildren(fresh);
      title.textContent = (r.main.getAttribute('data-title') || '').split(' - ')[0] || title.textContent;
      h.runPage(fresh);
      if (done) done(fresh);
    }).catch(function () { location.assign(href); });
  }
  function showNode(body, title, node, label) {
    var fresh = document.createElement('div');
    fresh.appendChild(node);
    body.replaceChildren(fresh);
    if (label) title.textContent = label;
    h.runPage(fresh);
  }

  var drawer = document.getElementById('drawer');
  var dBody = document.getElementById('drawer-body');
  var dTitle = document.getElementById('drawer-title');
  var dFull = document.getElementById('drawer-full');
  var dBack = null;
  h.drawer = {
    open: function (what, label) {
      if (!drawer) return;
      dBack = document.activeElement;
      if (typeof what === 'string') {
        dFull.hidden = false; dFull.href = what;
        loadInto(what, dBody, dTitle);
      } else {
        dFull.hidden = true;
        showNode(dBody, dTitle, what, label);
      }
      drawer.hidden = false;
      void drawer.offsetWidth;
      drawer.classList.add('open');
      drawer.querySelector('[data-drawer-close]').focus();
    },
    close: function () {
      if (!drawer || drawer.hidden) return;
      drawer.classList.remove('open');
      setTimeout(function () { drawer.hidden = true; dBody.replaceChildren(); }, 200);
      if (dBack && dBack.focus) dBack.focus();
    }
  };
  var modal = document.getElementById('modal');
  var mBody = document.getElementById('modal-body');
  var mTitle = document.getElementById('modal-title');
  h.modal = {
    open: function (what, label) {
      if (!modal || !modal.showModal) return;
      if (typeof what === 'string') loadInto(what, mBody, mTitle);
      else showNode(mBody, mTitle, what, label);
      if (!modal.open) modal.showModal();
    },
    close: function () { if (modal && modal.open) modal.close(); }
  };
  if (modal) modal.addEventListener('close', function () { mBody.replaceChildren(); });

  document.addEventListener('click', function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
    var a = e.target.closest('a[data-drawer], a[data-modal]');
    if (a) {
      e.preventDefault();
      if (a.hasAttribute('data-drawer')) h.drawer.open(a.href); else h.modal.open(a.href);
      return;
    }
    if (e.target.closest('[data-drawer-close]')) h.drawer.close();
    if (e.target.closest('[data-modal-close]')) h.modal.close();
    if (dFull && e.target.closest('#drawer-full')) h.drawer.close();
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && drawer && !drawer.hidden && !(modal && modal.open)) h.drawer.close();
  });

  // ------------------------------------------------- command palette
  var pal = document.getElementById('palette');
  var q = document.getElementById('palette-q');
  var list = document.getElementById('palette-list');
  var providers = [];
  var items = [], active = 0, ask = 0;
  h.palette = {
    // fn(query) returns [{label, href, hint}] or a Promise of it; an item
    // may carry run() instead of href.
    register: function (fn) { providers.push(fn); },
    open: function () {
      if (!pal || !pal.showModal) return;
      q.value = '';
      render('');
      if (!pal.open) pal.showModal();
      q.focus();
    },
    close: function () { if (pal && pal.open) pal.close(); }
  };
  function words(s) { return s.toLowerCase().split(/\s+/).filter(Boolean); }
  function matches(label, query) {
    var l = label.toLowerCase();
    return words(query).every(function (w) { return l.indexOf(w) >= 0; });
  }
  // Built in: every page in the sidebar and the header's menus, and a search
  // of the project's calls.
  h.palette.register(function (query) {
    var out = [], seen = {};
    [].slice.call(document.querySelectorAll('#sidenav a[href], header.top .menu a[href]'))
      .forEach(function (a) {
        var label = a.textContent.replace(/\s+/g, ' ').trim();
        var grp = a.closest('.grp');
        var hint = grp && grp.querySelector('.navh') ? grp.querySelector('.navh').textContent
          : (a.closest('details') ? a.closest('details').querySelector('summary').textContent.trim() : '');
        var key = a.getAttribute('href');
        if (!label || seen[key] || !matches(label + ' ' + hint, query)) return;
        seen[key] = 1;
        out.push({label: label, href: a.href, hint: hint});
      });
    if (query.trim()) {
      out.push({label: 'Search calls for "' + query.trim() + '"',
                href: '/p/' + shell + '/calls?q=' + encodeURIComponent(query.trim()), hint: 'Calls'});
    }
    return out;
  });
  function paint() {
    list.replaceChildren();
    items.forEach(function (it, i) {
      var li = document.createElement('li');
      li.setAttribute('role', 'option');
      li.setAttribute('aria-selected', i === active ? 'true' : 'false');
      var t = document.createElement('span');
      t.textContent = it.label;
      li.appendChild(t);
      if (it.hint) {
        var hnt = document.createElement('span');
        hnt.className = 'hint'; hnt.textContent = it.hint;
        li.appendChild(hnt);
      }
      li.addEventListener('click', function () { go(i); });
      list.appendChild(li);
    });
  }
  function render(query) {
    var mine = ++ask;
    items = []; active = 0;
    providers.forEach(function (fn) {
      var got;
      try { got = fn(query); } catch (err) { got = []; }
      if (got && typeof got.then === 'function') {
        got.then(function (more) {
          if (mine !== ask || !more) return;
          items = items.concat(more); paint();
        }, function () {});
      } else if (got) {
        items = items.concat(got);
      }
    });
    paint();
  }
  function go(i) {
    var it = items[i];
    if (!it) return;
    h.palette.close();
    if (it.run) it.run(); else if (it.href) h.navigate(it.href);
  }
  if (pal) {
    q.addEventListener('input', function () { render(q.value); });
    q.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        if (items.length) active = (active + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length;
        paint();
      } else if (e.key === 'Enter') {
        e.preventDefault(); go(active);
      }
    });
    pal.addEventListener('click', function (e) { if (e.target === pal) h.palette.close(); });
  }
  document.addEventListener('keydown', function (e) {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === 'k' || e.key === 'K')) {
      e.preventDefault();
      if (pal && pal.open) h.palette.close(); else h.palette.open();
    }
  });
  document.addEventListener('click', function (e) {
    if (e.target.closest('[data-palette-open]')) h.palette.open();
  });
})(window.hotato);
"""
