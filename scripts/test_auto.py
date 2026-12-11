#!/usr/bin/env python3
"""Headless smoke test for the in-page JS autopilot.

Starts a local 1-player game against the AI, injects js/adapter.js + the autopilot
core, and lets the page drive itself (no Playwright input at all). Prints one
line a second so we can see it move, shoot and dodge.

    python3 test_auto.py --seconds 120
"""
import argparse
import asyncio
import os
import sys

from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from driver import ADAPTER_JS, read_assignments, snapshot  # noqa: E402
from solo import setup_solo  # noqa: E402

ap0 = argparse.ArgumentParser(add_help=False)
ap0.add_argument("--core", default=os.path.join(ROOT, "js", "autopilot_core.js"))
_core_args, _ = ap0.parse_known_args()
CORE = open(_core_args.core).read()


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=120)
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--video", default=None)
    ap.add_argument("--core", default=os.path.join(ROOT, "js", "autopilot_core.js"))
    args = ap.parse_args()
    core = open(args.core).read()

    logs = []
    errors = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader",
                  "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"],
        )
        ctx = await browser.new_context(
            viewport={"width": 1280, "height": 900},
            record_video_dir=args.video,
            record_video_size={"width": 1280, "height": 900}) if args.video else None
        page = await ctx.new_page() if ctx else await browser.new_page(
            viewport={"width": 1280, "height": 900})
        page.on("console", lambda m: logs.append("%s: %s" % (m.type, m.text)))
        page.on("pageerror", lambda e: errors.append(str(e)[:300]))

        snap = await setup_solo(page, "mouse")
        assign = await read_assignments(page)
        print("[test] round %s, assignments %r, tanks %s"
              % (snap["round"], assign, [t["id"] for t in snap["tanks"]]))

        # install the autopilot (adapter is already in the page)
        print("[test] inject:", await page.evaluate(core))

        start_round = snap["round"]
        rounds_seen = []
        outcomes = []
        t0 = asyncio.get_event_loop().time()
        round_t0 = t0
        flags = {"we": False, "they": False}
        last_pos = None
        moved_total = 0.0
        while asyncio.get_event_loop().time() - t0 < args.seconds:
            await asyncio.sleep(1.0)
            snap = await snapshot(page)
            st = await page.evaluate("() => window.__auto && window.__auto.status()")
            if not snap:
                print("[test] no snapshot"); continue
            rnd = snap.get("round")
            me = None
            for t in snap["tanks"]:
                if t["id"] == (st or {}).get("pid"):
                    me = t
            others = [t for t in snap["tanks"] if t["id"] != (st or {}).get("pid")]
            if me is not None and not me["alive"]:
                flags["we"] = True
            if any(not t["alive"] for t in others):
                flags["they"] = True
            if rnd != start_round and rnd not in rounds_seen:
                outcome = ("win" if flags["they"] and not flags["we"]
                           else "loss" if flags["we"] and not flags["they"] else "draw")
                outcomes.append(outcome)
                print("[test] >>> new round %s after %.1fs -> %s (%d/%d), tally %r"
                      % (rnd, asyncio.get_event_loop().time() - round_t0, outcome,
                         len(rounds_seen) + 1, args.rounds, outcomes))
                rounds_seen.append(rnd)
                flags = {"we": False, "they": False}
                round_t0 = asyncio.get_event_loop().time()
                if len(rounds_seen) >= args.rounds:
                    break
            pos = (round(me["x"]), round(me["y"])) if me else None
            if last_pos and pos:
                moved_total += ((pos[0] - last_pos[0]) ** 2 + (pos[1] - last_pos[1]) ** 2) ** 0.5
            last_pos = pos
            print("[test] r=%s state=%s pid=%s me=%s alive=%s rot=%.2f mode=%s ticks=%s "
                  "shells=%d ours=%d shots=%s sb=%s ms=%s/%s/%s enemy_alive=%s moved=%.0f err=%s"
                  % (rnd, snap.get("state"), (st or {}).get("pid"), pos,
                     me["alive"] if me else "-", me["rot"] if me else 0,
                     (st or {}).get("mode"), (st or {}).get("ticks"),
                     len(snap["projectiles"]),
                     len([p for p in snap["projectiles"] if p["owner"] == (st or {}).get("pid")]),
                     (st or {}).get("shots"), (st or {}).get("selfblock"),
                     (st or {}).get("lastMs"), (st or {}).get("avgMs"), (st or {}).get("maxMs"),
                     [t["alive"] for t in others], moved_total,
                     (st or {}).get("error")))

        await page.screenshot(path="auto_test.png")
        await page.evaluate("() => window.__auto && window.__auto.stop()")
        final = await snapshot(page)
        if ctx is not None:
            await ctx.close()
        await browser.close()

    print("\n[test] console tail:")
    for line in logs[-15:]:
        print("   ", line)
    print("[test] page errors:", errors[:5])
    print("[test] rounds seen:", rounds_seen)
    print("[test] outcomes:", outcomes)
    if final:
        print("[test] final scores:", final.get("scores"))


if __name__ == "__main__":
    asyncio.run(main())
