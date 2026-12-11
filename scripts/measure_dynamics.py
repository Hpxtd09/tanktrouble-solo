#!/usr/bin/env python3
"""Measure the real tank dynamics from a live local game.

Runs the existing autopilot so the tank gets a natural mix of throttle/turn
commands, records the tank state at ~60Hz and the exact action the policy
pushed into the game, then fits

    a = ACCEL * throttle - DRAG * speed

and the steering rate. Local single-player only.

    python3 measure_dynamics.py --seconds 90
"""
import argparse
import asyncio
import bisect
import json
import math
import os
import sys

import numpy as np
from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from driver import read_assignments, snapshot  # noqa: E402
from solo import setup_solo  # noqa: E402

CORE = open(os.path.join(os.path.dirname(HERE), "js", "autopilot_core.js")).read()

RECORDER = r"""
(pid) => {
  const TT = window.__tt;
  if (!TT) return 'no adapter';
  if (window.__mrec && window.__mrec.timer) clearInterval(window.__mrec.timer);
  const R = window.__mrec = { timer: null, samples: [], cmds: [], pid: pid };
  const orig = TT.inputs;
  TT.inputs = function (ch, act) {
    if (ch === 'mouse' && act) {
      R.cmds.push({ t: performance.now() / 1000, h: act.heading, thr: act.throttle | 0 });
    }
    return orig.apply(this, arguments);
  };
  R.timer = setInterval(() => {
    const s = TT.snapshot();
    if (!s || s.state !== 'in round') return;
    let me = null;
    for (const t of s.tanks) if (t.id === pid) me = t;
    if (!me || !me.alive) return;
    R.samples.push({ t: s.t, round: s.round, x: me.x, y: me.y, rot: me.rot,
                     vx: me.vx, vy: me.vy });
  }, 16);
  return 'recorder on';
}
"""


def norm(a):
    a = (a + math.pi) % (2 * math.pi)
    if a < 0:
        a += 2 * math.pi
    return a - math.pi


def fit(samples, cmds):
    ct = [c["t"] for c in cmds]
    rows, rates = [], []
    for i in range(len(samples) - 1):
        a, b = samples[i], samples[i + 1]
        dt = b["t"] - a["t"]
        if dt < 0.006 or dt > 0.06 or a["round"] != b["round"]:
            continue
        j = bisect.bisect_right(ct, a["t"]) - 1
        if j < 0:
            continue
        cmd = cmds[j]
        # only intervals where the command stayed put for a while
        if j + 1 < len(cmds) and cmds[j + 1]["t"] < b["t"]:
            continue
        thr = cmd["thr"]
        ca, sa = math.cos(a["rot"]), math.sin(a["rot"])
        s0 = a["vx"] * ca + a["vy"] * sa
        s1 = b["vx"] * ca + b["vy"] * sa
        acc = (s1 - s0) / dt
        if abs(acc) > 8000:          # collision / teleport
            continue
        rows.append((thr, s0, acc, dt))
        err = norm(cmd["h"] - a["rot"])
        if abs(err) > 0.5:
            dr = norm(b["rot"] - a["rot"])
            rates.append(dr / dt)
    A = np.array([[r[0], -r[1]] for r in rows], dtype=float)
    y = np.array([r[2] for r in rows], dtype=float)
    good = np.ones(len(y), dtype=bool)
    for _ in range(3):
        sol, *_ = np.linalg.lstsq(A[good], y[good], rcond=None)
        res = y - A @ sol
        sd = res[good].std() or 1.0
        good = np.abs(res) < 2.5 * sd
    accel, drag = sol
    sp = [r[1] for r in rows]
    return {
        "n": len(rows),
        "ACCEL": float(accel),
        "DRAG": float(drag),
        "VMAX": float(np.percentile([abs(v) for v in sp if v > 0], 95)) if sp else 0,
        "VMAX_REV": float(np.percentile([abs(v) for v in sp if v < -60], 95)) if any(v < -60 for v in sp) else 0,
        "TURN_RATE": float(np.percentile([abs(r) for r in rates], 90)) if rates else 0,
        "n_turn": len(rates),
    }


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=90)
    args = ap.parse_args()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader",
                  "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        page = await browser.new_page(viewport={"width": 1280, "height": 900})
        snap = await setup_solo(page, "mouse")
        assign = await read_assignments(page)
        pid = next((p for p, ch in assign.items() if ch == "mouse"), None)
        if pid is None:
            raise RuntimeError("no mouse player: %r" % (assign,))
        print("[meas] pid", pid, "round", snap.get("round"))
        print("[meas]", await page.evaluate(RECORDER, pid))
        print("[meas] autopilot:", await page.evaluate(CORE))
        await asyncio.sleep(args.seconds)
        data = await page.evaluate("() => ({s: window.__mrec.samples, c: window.__mrec.cmds})")
        await page.evaluate("() => { if (window.__mrec) clearInterval(window.__mrec.timer); "
                            "window.__auto && window.__auto.stop(); }")
        await browser.close()

    samples, cmds = data["s"], data["c"]
    print("[meas] samples %d cmds %d" % (len(samples), len(cmds)))
    out = fit(samples, cmds)
    print("[meas] fit:", json.dumps(out, indent=2))
    open("dyn_samples.json", "w").write(json.dumps(data))
    print("[meas] raw -> dyn_samples.json")


if __name__ == "__main__":
    asyncio.run(main())
