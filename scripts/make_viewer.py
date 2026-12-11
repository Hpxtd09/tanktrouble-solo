#!/usr/bin/env python3
"""Turn recorded dodge-training runs into one self-contained HTML replay.

    python3 scripts/dodge_train.py --bullets 100 --tries 1 --record /tmp/rec
    python3 scripts/make_viewer.py replay.html /tmp/rec_*.json

Everything (data, canvas, controls) ends up in a single file with no network
access, so it can simply be opened by double-clicking it.
"""
import json
import os
import sys

HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>dodge training replay</title>
<style>
  :root { color-scheme: dark; }
  body { margin: 0; background: #10131a; color: #dfe6f2;
         font: 13px/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  header { padding: 10px 14px 6px; }
  h1 { font-size: 15px; margin: 0 0 6px; font-weight: 600; letter-spacing: .2px; }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 6px 0; }
  button, select { background: #1d2432; color: #dfe6f2; border: 1px solid #303a4d;
                   border-radius: 5px; padding: 4px 10px; font: inherit; cursor: pointer; }
  button:hover { background: #263041; }
  button.on { background: #2b6cb0; border-color: #3b82f6; }
  input[type=range] { width: 320px; accent-color: #3b82f6; }
  #wrap { padding: 0 14px 4px; }
  canvas { width: 100%; max-width: 1100px; background: #0b0e14; border: 1px solid #232b39;
           border-radius: 6px; display: block; }
  #hud { display: flex; gap: 18px; flex-wrap: wrap; padding: 6px 14px; color: #9fb0c9; }
  #hud b { color: #e8eefb; font-weight: 600; }
  #death { white-space: pre-wrap; margin: 6px 14px 24px; padding: 10px 12px;
           background: #161c27; border: 1px solid #232b39; border-radius: 6px;
           max-width: 1100px; font-size: 12px; color: #c8d4e6; }
  .key { display: inline-block; width: 9px; height: 9px; border-radius: 50%;
         margin-right: 5px; vertical-align: 1px; }
</style></head>
<body>
<header>
  <h1>dodge training — 100 shells, live replay</h1>
  <div class="row" id="runs"></div>
  <div class="row">
    <button id="play">pause</button>
    <button id="restart">restart</button>
    <select id="speed">
      <option value="0.25">0.25x</option><option value="0.5">0.5x</option>
      <option value="1" selected>1x</option><option value="2">2x</option>
      <option value="4">4x</option>
    </select>
    <input type="range" id="scrub" min="0" max="1000" value="0">
    <span id="clock">0.00s</span>
  </div>
  <div class="row" style="color:#8d9cb4">
    <span><span class="key" style="background:#f6c343"></span>shell</span>
    <span><span class="key" style="background:#ef4444"></span>shell predicted to hit us if we stood still</span>
    <span><span class="key" style="background:#3b82f6"></span>tank</span>
    <span><span class="key" style="background:#22c55e"></span>the manoeuvre the planner picked</span>
  </div>
</header>
<div id="wrap"><canvas id="cv"></canvas></div>
<div id="hud"></div>
<div id="death"></div>
<script>
const RUNS = __DATA__;
let run = 0, t = 0, playing = true, speed = 1, last = 0;
const cv = document.getElementById('cv'), ctx = cv.getContext('2d');
const hud = document.getElementById('hud'), death = document.getElementById('death');
const scrub = document.getElementById('scrub'), clock = document.getElementById('clock');
const playBtn = document.getElementById('play');

function cur() { return RUNS[run]; }
function duration() { const d = cur(); return d.frames[d.frames.length - 1].t; }

function setupRun(i) {
  run = i; t = 0;
  const d = cur();
  cv.width = Math.round(d.map.x1 - d.map.x0);
  cv.height = Math.round(d.map.y1 - d.map.y0);
  death.textContent = d.death || ('survived ' + d.t.toFixed(2) + 's with ' + d.shells + ' shells in the air');
  document.querySelectorAll('#runs button').forEach((b, k) => b.className = k === i ? 'on' : '');
  draw();
}

function lerp(a, b, f) { return a + (b - a) * f; }

function sample(d, time) {
  const n = d.frames.length;
  let i = Math.floor(time / d.dt);
  if (i < 0) i = 0;
  if (i > n - 2) i = Math.max(0, n - 2);
  const a = d.frames[i], b = d.frames[Math.min(n - 1, i + 1)];
  const span = Math.max(1e-6, b.t - a.t), f = Math.min(1, Math.max(0, (time - a.t) / span));
  return { a, b, f };
}

function draw() {
  const d = cur(), s = sample(d, t), a = s.a, b = s.b, f = s.f;
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.clearRect(0, 0, cv.width, cv.height);
  ctx.translate(-d.map.x0, -d.map.y0);

  // floor tiles
  ctx.fillStyle = '#0e131c';
  ctx.fillRect(d.map.x0, d.map.y0, d.map.x1 - d.map.x0, d.map.y1 - d.map.y0);
  ctx.strokeStyle = '#161d29'; ctx.lineWidth = 1;
  for (let x = d.map.x0; x <= d.map.x1; x += 200) {
    ctx.beginPath(); ctx.moveTo(x, d.map.y0); ctx.lineTo(x, d.map.y1); ctx.stroke();
  }
  for (let y = d.map.y0; y <= d.map.y1; y += 200) {
    ctx.beginPath(); ctx.moveTo(d.map.x0, y); ctx.lineTo(d.map.x1, y); ctx.stroke();
  }

  // walls
  ctx.fillStyle = '#39465c';
  for (const w of d.walls) ctx.fillRect(w[0], w[1], w[2] - w[0], w[3] - w[1]);

  // plan the tank is executing
  if (a.plan && a.plan.length > 1) {
    ctx.strokeStyle = '#22c55e'; ctx.lineWidth = 2; ctx.globalAlpha = 0.65;
    ctx.beginPath(); ctx.moveTo(a.plan[0][0], a.plan[0][1]);
    for (const p of a.plan) ctx.lineTo(p[0], p[1]);
    ctx.stroke(); ctx.globalAlpha = 1;
  }

  // shells
  const threats = new Set(a.ids || []);
  const bpos = new Map();
  (b.sid || []).forEach((id, k) => bpos.set(id, b.sh[k]));
  (a.sid || []).forEach((id, k) => {
    const p = a.sh[k]; if (!p) return;
    let x = p[0], y = p[1];
    const q = bpos.get(id);
    if (q && Math.hypot(q[0] - p[0], q[1] - p[1]) < 120) {
      x = lerp(p[0], q[0], f); y = lerp(p[1], q[1], f);
    }
    const hot = threats.has(id);
    ctx.fillStyle = hot ? '#ef4444' : '#f6c343';
    ctx.beginPath(); ctx.arc(x, y, hot ? 7 : 5, 0, 6.283); ctx.fill();
    if (hot) {
      ctx.strokeStyle = 'rgba(239,68,68,.35)'; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(x, y, 26, 0, 6.283); ctx.stroke();
    }
  });

  // tank
  const mx = lerp(a.me[0], b.me[0], f), my = lerp(a.me[1], b.me[1], f);
  const mr = lerp(a.me[2], b.me[2], f);
  ctx.save();
  ctx.translate(mx, my); ctx.rotate(mr);
  ctx.fillStyle = '#3b82f6'; ctx.fillRect(-23, -30, 46, 60);
  ctx.fillStyle = '#93c5fd'; ctx.fillRect(18, -5, 26, 10);   // barrel, forward = +x
  ctx.restore();

  // HUD
  const info = [
    ['time', t.toFixed(2) + 's'],
    ['shells', d.shells],
    ['heading at us', (a.ids || []).length],
    ['manoeuvres that survive', a.surv === null || a.surv === undefined ? '?' : a.surv],
    ['plan hit after', a.th === null || a.th === undefined ? 'never' : a.th.toFixed(2) + 's'],
    ['throttle', a.act[1] > 0 ? 'forward' : a.act[1] < 0 ? 'reverse' : 'coast'],
    ['speed', Math.abs(a.me[3]).toFixed(0) + ' u/s']
  ];
  hud.innerHTML = info.map(([k, v]) => k + ' <b>' + v + '</b>').join('');
  clock.textContent = t.toFixed(2) + 's';
  scrub.value = String(Math.round(1000 * t / Math.max(0.001, duration())));
}

function tick(now) {
  if (!last) last = now;
  const dt = Math.min(0.1, (now - last) / 1000);
  last = now;
  if (playing) {
    t += dt * speed;
    if (t >= duration()) { t = duration(); playing = false; playBtn.textContent = 'play'; }
  }
  draw();
  requestAnimationFrame(tick);
}

function buildRuns() {
  const box = document.getElementById('runs');
  RUNS.forEach((d, i) => {
    const b = document.createElement('button');
    b.textContent = d.shells + ' shells · seed ' + d.seed + ' · ' +
                    (d.alive ? 'survived ' + d.t.toFixed(1) + 's' : 'died ' + d.t.toFixed(2) + 's');
    b.onclick = () => setupRun(i);
    box.appendChild(b);
  });
}

playBtn.onclick = () => {
  playing = !playing;
  if (playing && t >= duration()) t = 0;
  playBtn.textContent = playing ? 'pause' : 'play';
};
document.getElementById('restart').onclick = () => { t = 0; playing = true; playBtn.textContent = 'pause'; };
document.getElementById('speed').onchange = (e) => { speed = parseFloat(e.target.value); };
scrub.oninput = (e) => { t = duration() * parseFloat(e.target.value) / 1000; };

buildRuns();
setupRun(0);
requestAnimationFrame(tick);
</script>
</body></html>
"""


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "replay.html"
    files = sys.argv[2:]
    if not files:
        print("usage: make_viewer.py out.html run1.json [run2.json ...]")
        return
    runs = []
    for path in files:
        with open(path) as fh:
            runs.append(json.load(fh))
    runs.sort(key=lambda d: (d["shells"], d["seed"]))
    html = HTML.replace("__DATA__", json.dumps(runs, separators=(",", ":")))
    with open(out, "w") as fh:
        fh.write(html)
    print("%s  (%d runs, %.0f kB)" % (out, len(runs), os.path.getsize(out) / 1024.0))


if __name__ == "__main__":
    main()
