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
p code{overflow-wrap:anywhere}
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
.cmp .inline>div{flex-basis:100%%}
@media(min-width:700px){.cmp .inline>div{flex-basis:200px}.cmp .inline>div.fit{flex-basis:auto}}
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
.checks.scroll{max-height:180px;overflow:auto}.preview{margin:14px 0}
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
(function () {
  // Run detail: poll the status JSON while calls are queued or running.
  var live = document.querySelector('[data-poll]');
  if (!live) return;
  var url = live.getAttribute('data-poll');
  var ran = {passed: 1, failed: 1, completed: 1, error: 1};
  function dur(x) {  // mirrors deps.fmt_dur
    var s = Math.round(x);
    return s >= 60 ? Math.floor(s / 60) + 'm ' + ('0' + (s % 60)).slice(-2) + 's' : s + 's';
  }
  function tick() {
    fetch(url, {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) {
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
        else location.reload();
      })
      .catch(function () { setTimeout(tick, 5000); });
  }
  setTimeout(tick, 2000);
})();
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
(function () {
  // Call page: one playhead on the waveform and the turn timeline, seek from
  // a marker, a transcript line, a comment or the waveform, and the
  // transcript line under the playhead highlighted.
  var audio = document.getElementById('call-audio');
  var view = document.querySelector('[data-callview]');
  function num(el, k) { return parseFloat(el.getAttribute(k)) || 0; }
  var dur = view ? num(view, 'data-dur') : 0;
  var x0 = view ? num(view, 'data-x0') : 0, pw = view ? num(view, 'data-pw') : 0;
  var vw = view ? num(view, 'data-vw') : 0;
  var heads = [].slice.call(document.querySelectorAll('svg.wave line.ph'));
  var tl = document.querySelector('[data-playhead] svg');
  if (tl && dur) {
    var holder = tl.parentNode, ln = document.createElementNS('http://www.w3.org/2000/svg', 'line');
    ln.setAttribute('class', 'ph');
    ln.setAttribute('y1', holder.getAttribute('data-y1'));
    ln.setAttribute('y2', holder.getAttribute('data-y2'));
    ln.setAttribute('stroke-width', '2');
    ln.setAttribute('visibility', 'hidden');
    tl.appendChild(ln); heads.push(ln);
  }
  var lines = [].slice.call(document.querySelectorAll('.tline[data-t]'));
  var list = document.querySelector('ol.transcript');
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
  document.addEventListener('click', function (e) {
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
      var inp = document.getElementById(n.getAttribute('data-now-into'));
      if (inp) { inp.value = audio.currentTime.toFixed(2); inp.focus(); }
    }
  });
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    var s = e.target.closest('[data-seek][role=button]');
    if (s) { e.preventDefault(); seek(parseFloat(s.getAttribute('data-seek'))); }
  });
  // Call list: select every row, and no bulk submit with nothing selected.
  document.addEventListener('change', function (e) {
    var all = e.target.closest('[data-check-all]');
    if (!all) return;
    var name = all.getAttribute('data-check-all');
    [].slice.call(document.querySelectorAll('input[type=checkbox][name="' + name + '"]'))
      .forEach(function (b) { b.checked = all.checked; });
  });
  document.addEventListener('submit', function (e) {
    var btn = e.target.querySelector('[data-needs-checked]');
    if (!btn) return;
    var name = btn.getAttribute('data-needs-checked');
    if (!e.target.querySelector('input[name="' + name + '"]:checked')) e.preventDefault();
  });
})();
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
@media (max-width:560px){svg.wave{min-width:600px}.tl svg.tl-svg{min-width:560px}.tl[data-playhead]::before,.tl:has(svg.wave)::before{content:"Swipe sideways to see the whole call";display:block;position:sticky;left:0;font-size:12px;color:%(muted)s}.inline label{overflow-wrap:anywhere}.inline>div{min-width:0;max-width:100%%}.inline input,.inline select,.inline textarea{max-width:100%%;min-width:0}}
.regression{border-color:%(ember)s}
@media (max-width:560px){.replies .stat{padding:10px}.replies .stat .v{font-size:19px}
 .pagehead .actions,.pinform{width:100%%}.pinform button,.pinform select{flex:1 1 auto}}
""" % _C
for _k, _col in FAULT_COLORS.items():
    APP_CSS += (".dot.f-%(k)s{background:%(c)s}.chip.fault.f-%(k)s{border-color:%(c)s;color:%(c)s}"
                ".chip.fault.f-%(k)s.crit{background:%(c)s;color:%(on)s}\n"
                % {"k": _k, "c": _col, "on": _C["on_accent"]})

APP_JS += """
(function () {
  // Calls list: a header sorts the rows shown (unless the server sorts the
  // whole match: then the header is a link), empty values last; and a
  // loading note while a filter or a sort link loads.
  var table = document.querySelector('table[data-sortable]');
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
    var t = document.querySelector('[data-loading-target]');
    var n = document.querySelector('[data-loading-note]');
    if (t) { t.classList.add('busy'); t.setAttribute('aria-busy', 'true'); }
    if (n) n.hidden = false;
  }
  document.addEventListener('submit', function (e) {
    if (e.target.matches('[data-loading-form]')) busy();
  });
  document.addEventListener('click', function (e) {
    var a = e.target.closest('a[data-loading-link]');
    if (a && !e.metaKey && !e.ctrlKey && !e.shiftKey) busy();
  });
  window.addEventListener('pageshow', function () {
    var t = document.querySelector('[data-loading-target]');
    var n = document.querySelector('[data-loading-note]');
    if (t) { t.classList.remove('busy'); t.removeAttribute('aria-busy'); }
    if (n) n.hidden = true;
  });
})();
"""

# ------------------------------------------------------------ background jobs
# (jobs.py): a page sent back with a running job polls its status document and
# reloads once the job finishes.

APP_CSS += """
.chip.skipped{background:%(card2)s;color:%(cream)s;border-color:%(muted)s}
.filters.top .inline{align-items:flex-start}
pre.wrap{white-space:pre-wrap;overflow-wrap:anywhere}
@media (max-width:700px){
table.stacked,table.stacked tbody,table.stacked tr,table.stacked td{display:block;width:100%%}
table.stacked thead{position:absolute;left:-9999px}
table.stacked tr{padding:12px 0;border-bottom:1px solid %(muted)s}
table.stacked td{border:0;padding:4px 0;text-align:left}
table.stacked td[data-label]::before{content:attr(data-label);display:block;font-size:12px;color:%(muted)s}
}
""" % _C

APP_JS += """
(function () {
  var form = document.querySelector('form[data-preview]');
  if (!form) return;
  var out = form.querySelector('[data-preview-text]'), timer = null;
  function ask() {
    var q = new URLSearchParams();
    new FormData(form).forEach(function (v, k) { if (k !== 'csrf_token') q.append(k, v); });
    fetch(form.getAttribute('data-preview') + '?' + q.toString(), {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) { return r.json(); })
      .then(function (d) { out.textContent = d.sentence || d.error || ''; })
      .catch(function () {});
  }
  function later() { clearTimeout(timer); timer = setTimeout(ask, 250); }
  form.addEventListener('input', later);
  form.addEventListener('change', later);
  ask();
})();
"""

APP_JS += """
(function () {
  var live = document.querySelector('[data-job]');
  if (!live) return;
  var url = live.getAttribute('data-job');
  function tick() {
    fetch(url, {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) {
        var p = live.querySelector('[data-job-progress]');
        if (p && d.total) p.textContent = d.done + ' of ' + d.total;
        var c = live.querySelector('[data-job-count]');
        if (c) c.textContent = d.done;
        var s = live.querySelector('[data-job-status]');
        if (s) s.textContent = d.status;
        if (d.status === 'queued' || d.status === 'running') setTimeout(tick, 2000);
        else location.reload();
      })
      .catch(function () { setTimeout(tick, 5000); });
  }
  setTimeout(tick, 1500);
})();
"""

APP_CSS += """
.case-import input[type=file]{min-width:0;padding:8px}
.case-import input::file-selector-button{background:%(card2)s;border:1px solid %(line)s;
 color:%(cream)s;border-radius:6px;padding:6px 9px;margin-right:10px;cursor:pointer}
.case-import details{margin:12px 0}.case-import summary{cursor:pointer;color:%(info)s}
.case-id,.case-list td,.case-lines td,.case-lines .mono,.verdict .why{overflow-wrap:anywhere}
.proof-quote{margin-top:8px;border-left:2px solid %(ember)s;padding-left:10px}
.proof-quote q{font-weight:600}
@media(max-width:700px){
 nav.main.case-tabs{flex-wrap:wrap;gap:2px}
 nav.main.case-tabs a{padding:6px 9px}
 .case-import .grid{grid-template-columns:minmax(0,1fr);gap:0}
 .case-lines td .inline>div{flex-basis:110px}
}
""" % _C
