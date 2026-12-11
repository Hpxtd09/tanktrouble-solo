#!/usr/bin/env python3
"""Scripted phase measurement of tank steering and coasting.

No autopilot: the page holds one command at a time so each phase is clean.

  1. turn   : command heading = rot+1.2, throttle 0  -> steering rate
  2. accel  : heading = rot, throttle +1             -> acceleration / top speed
  3. coast  : heading = rot, throttle 0              -> drag
  4. reverse: heading = rot, throttle -1             -> reverse top speed

    python3 measure_turn.py
"""
import asyncio
import json
import math
import os
import sys

import numpy as np
from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from driver import read_assignments  # noqa: E402
from solo import setup_solo  # noqa: E402

LOOP = r"""
(pid) => {
  var TT = window.__tt;
  TT.channelPlayerIds.mouse = pid;
  if (window.__mloop && window.__mloop.timer) clearInterval(window.__mloop.timer);
  var L = window.__mloop = { timer: null, samples: [], cmd: { h: null, thr: 0 }, pid: pid };
  var canvas = TT.game().canvas, content = document.getElementById('content');
  L.timer = setInterval(function () {
    var s = TT.snapshot();
    if (!s || s.state !== 'in round') return;
    var me = null;
    for (var i = 0; i < s.tanks.length; i++) if (s.tanks[i].id === pid) me = s.tanks[i];
    if (!me || !me.alive) return;
    var h = (L.cmd.h === null) ? me.rot : L.cmd.h;
    var ops = TT.inputs('mouse', { heading: h, throttle: L.cmd.thr, fire: false });
    if (ops.cursor) {
      var o = { clientX: ops.cursor[0], clientY: ops.cursor[1], bubbles: true,
                cancelable: true, view: window };
      canvas.dispatchEvent(new MouseEvent('mousemove', o));
      document.dispatchEvent(new MouseEvent('mousemove', o));
    }
    L.samples.push({ t: s.t, rot: me.rot, vx: me.vx, vy: me.vy, x: me.x, y: me.y });
  }, 16);
  return 'loop on';
}
"""


def norm(a):
    a = (a + math.pi) % (2 * math.pi)
    if a < 0:
        a += 2 * math.pi
    return a - math.pi


def speed(vx, vy, rot):
    return vx * math.cos(rot) + vy * math.sin(rot)


async def phase(page, h, thr, secs):
    await page.evaluate("(c) => { window.__mloop.cmd = c; }", {"h": h, "thr": thr})
    await asyncio.sleep(secs)
    return await page.evaluate("() => { var a = window.__mloop.samples.slice(); window.__mloop.samples = []; return a; }")


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader",
                  "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        page = await browser.new_page(viewport={"width": 1280, "height": 900})
        snap = await setup_solo(page, "mouse")
        assign = await read_assignments(page)
        pid = next((p for p, ch in assign.items() if ch == "mouse"), None)
        print("[turn] pid", pid, "round", snap.get("round"))
        print("[turn]", await page.evaluate(LOOP, pid))
        await page.wait_for_timeout(600)

        # rot0 = current facing; turn toward +1.2 rad
        st = await page.evaluate("() => { var s=window.__tt.snapshot(); var p=window.__mloop.pid;"
                                 " for (var t of s.tanks) if (t.id===p) return t.rot; return null; }")
        turn = await phase(page, norm(st + 1.2), 0, 0.8)
        acc = await phase(page, None, 1, 2.2)
        coast = await phase(page, None, 0, 1.0)
        rev = await phase(page, None, -1, 1.6)
        await page.evaluate("() => { clearInterval(window.__mloop.timer); }")
        await browser.close()

    # steering rate: robust median of |drot/dt| while error is large
    rates = []
    for i in range(len(turn) - 1):
        dt = turn[i + 1]["t"] - turn[i]["t"]
        if 0.008 < dt < 0.03:
            rates.append(abs(norm(turn[i + 1]["rot"] - turn[i]["rot"])) / dt)
    rates = [r for r in rates if r < 15]
    print("[turn] steering |drot/dt| median %.2f  90pct %.2f  n=%d"
          % (np.median(rates), np.percentile(rates, 90), len(rates)))

    def acc_fit(samples):
        rows = []
        for i in range(len(samples) - 1):
            a, b = samples[i], samples[i + 1]
            dt = b["t"] - a["t"]
            if not (0.008 < dt < 0.03):
                continue
            s0 = speed(a["vx"], a["vy"], a["rot"])
            s1 = speed(b["vx"], b["vy"], b["rot"])
            rows.append((s0, (s1 - s0) / dt))
        return rows

    def fit_line(rows):
        A = np.array([[-r[0], 1.0] for r in rows])
        y = np.array([r[1] for r in rows])
        g = np.ones(len(y), bool)
        for _ in range(3):
            sol, *_ = np.linalg.lstsq(A[g], y[g], rcond=None)
            res = y - A @ sol
            sd = res[g].std() or 1
            g = np.abs(res) < 2.5 * sd
        return sol[0], sol[1]  # DRAG, ACCEL

    for name, data in (("accel", acc), ("reverse", rev)):
        rows = acc_fit(data)
        if len(rows) < 10:
            print("[turn]", name, "few samples", len(rows)); continue
        drag, a0 = fit_line(rows)
        sp = [abs(r[0]) for r in rows]
        print("[turn] %s n=%d ACCEL=%.0f DRAG=%.2f  speed50/90/max %.0f %.0f %.0f"
              % (name, len(rows), a0, drag, np.percentile(sp, 50),
                 np.percentile(sp, 90), max(sp)))

    rows = acc_fit(coast)
    if rows:
        drag, a0 = fit_line(rows)
        print("[turn] coast n=%d ACCEL=%.0f DRAG=%.2f (throttle 0 -> a=-drag*s)"
              % (len(rows), a0, drag))
    json.dump({"turn": turn, "acc": acc, "coast": coast, "rev": rev},
              open("turn_samples.json", "w"))


if __name__ == "__main__":
    asyncio.run(main())
