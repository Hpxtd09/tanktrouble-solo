#!/usr/bin/env python3
"""TankTrouble solo harness: one policy against the game's own AI (Laika).

A fresh session is configured for a single local player; the game then adds
its built-in AI opponent by itself ("Local game" with one player). Rounds are
played back to back and every round is scored as a win, a loss or a draw.

    python3 scripts/solo.py --policy policies/baseline.py --rounds 20

Same policy protocol as harness.py (JSON lines, {heading, throttle, fire}).
Local games only - never point this at an online match against real people.
"""
import argparse
import asyncio
import json
import os
import sys
import time

from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from driver import (ADAPTER_JS, BTN_CONTROL, BTN_LOCAL_GAME,  # noqa: E402
                    BTN_ONE_PLAYER, CHANNELS, Policy, apply_ops, build_obs,
                    read_assignments, snapshot)



async def setup_solo(page, channel):
    """Fresh session -> one local player -> local game with the built-in AI."""
    last_err = None
    for _ in range(3):
        await page.context.clear_cookies()
        await page.goto("https://www.tanktrouble.com/", wait_until="domcontentloaded",
                        timeout=60000)
        await page.wait_for_timeout(9000)
        await page.evaluate(ADAPTER_JS)

        await page.mouse.click(*BTN_ONE_PLAYER)
        await page.wait_for_timeout(3000)
        deadline = time.time() + 25
        while time.time() < deadline:
            await page.mouse.click(*BTN_CONTROL[channel])
            await page.wait_for_timeout(1200)
            if len(await read_assignments(page)) >= 1:
                break
        else:
            last_err = "control prompt never appeared"
            continue

        await page.mouse.click(*BTN_LOCAL_GAME)
        snap = None
        for _ in range(60):
            await page.wait_for_timeout(500)
            snap = await snapshot(page)
            if snap and snap.get("state") == "in round" and len(snap["tanks"]) >= 2:
                return snap
        last_err = "local game did not start: %r" % (snap,)
    await page.screenshot(path="solo_setup_failed.png")
    raise RuntimeError("could not start a solo game (%s)" % last_err)


async def main():
    ap = argparse.ArgumentParser(description="TankTrouble policy vs the built-in AI")
    ap.add_argument("--policy", required=True)
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--channel", default="mouse", choices=CHANNELS)
    ap.add_argument("--hz", type=float, default=20.0)
    ap.add_argument("--think", type=float, default=40.0)
    ap.add_argument("--round-timeout", type=float, default=120.0)
    ap.add_argument("--log", default=None)
    ap.add_argument("--shots", default=None)
    ap.add_argument("--shot-every", type=float, default=5.0)
    ap.add_argument("--headful", action="store_true")
    ap.add_argument("--overlay", action="store_true",
                    help="draw the debug overlay without opening a window")
    ap.add_argument("--watch", action="store_true",
                    help="draw the policy's predicted shell paths and decisions "
                         "on the game (implies --headful and HUNTER_DEBUG=1)")
    ap.add_argument("--video", default=None,
                    help="record the browser window to this directory (.webm)")
    ap.add_argument("--fps", type=int, default=25)
    ap.add_argument("--cdp", default=None,
                    help="attach to your own Chrome instead of launching one, "
                         "e.g. http://localhost:9222 (start Chrome with "
                         "--remote-debugging-port=9222)")
    args = ap.parse_args()
    if args.watch:
        args.headful = True
    if args.watch or args.overlay:
        os.environ["HUNTER_DEBUG"] = "1"

    name = os.path.splitext(os.path.basename(args.policy))[0]
    pol = Policy(args.policy, name, args.channel)
    log = open(args.log, "w") if args.log else None
    if args.shots:
        os.makedirs(args.shots, exist_ok=True)

    results = []
    async with async_playwright() as pw:
        own_browser = args.cdp is None
        if own_browser:
            browser = await pw.chromium.launch(
                headless=not args.headful,
                args=["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader",
                      "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"],
            )
            ctx = await browser.new_context(
                viewport={"width": 1280, "height": 900},
                record_video_dir=args.video,
                record_video_size={"width": 1280, "height": 900}) if args.video else None
            page = await ctx.new_page() if ctx else await browser.new_page(
                viewport={"width": 1280, "height": 900})
        else:
            # your own Chrome: do not touch its window size or close it later
            browser = await pw.chromium.connect_over_cdp(args.cdp)
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        page.on("pageerror", lambda e: print("[pageerror]", str(e)[:200]))

        snap = await setup_solo(page, args.channel)
        mine = {pid: ch for pid, ch in (await read_assignments(page)).items() if ch}
        if not mine:
            raise RuntimeError("no control assignment found")
        pol.player_id = next(iter(mine))
        await page.evaluate("(m) => { window.__tt.channelPlayerIds = m; }",
                            {args.channel: pol.player_id})
        print("[solo] %s -> %s (player %s), %d tanks in round %s"
              % (pol.name, args.channel, pol.player_id, len(snap["tanks"]), snap["round"]))

        if args.watch or args.overlay:
            await page.evaluate("() => window.__tt.overlay(true)")
            print("[solo] overlay on: predicted shell paths are drawn on the game")

        await pol.start()
        await pol.warmup()

        held = {}
        tick = 0
        period = 1.0 / args.hz
        round_id = snap["round"]
        round_start = time.time()
        reset = True
        deaths_before = {pid: sc.get("deaths", 0) for pid, sc in snap["scores"].items()}
        died = (False, False)
        next_shot = time.time()
        shot_i = 0

        while len(results) < args.rounds:
            t0 = time.time()
            snap = await snapshot(page)
            if not snap:
                await asyncio.sleep(0.1)
                continue

            if snap["round"] != round_id:
                # The game's scoreboard entries do not line up with player ids
                # the way they look, so score the round from what actually
                # happened on the field: whose tank stopped being alive.
                we_died, they_died = died
                if we_died and not they_died:
                    results.append("loss")
                elif they_died and not we_died:
                    results.append("win")
                else:
                    results.append("draw")
                print("[solo] round %s -> %s (scores %s)"
                      % (round_id, results[-1], snap["scores"]))
                round_id = snap["round"]
                round_start = time.time()
                deaths_before = {pid: sc.get("deaths", 0) for pid, sc in snap["scores"].items()}
                died = (False, False)
                reset = True

            for tk in snap["tanks"]:
                if tk["alive"]:
                    continue
                if tk["id"] == pol.player_id:
                    died = (True, died[1])
                else:
                    died = (died[0], True)

            if time.time() - round_start > args.round_timeout:
                results.append("draw")
                print("[solo] round %s -> draw (timeout)" % round_id)
                break

            obs = await build_obs(snap, pol, tick, reset)
            action = await pol.ask(obs, args.think / 1000.0)
            reset = False

            if args.watch or args.overlay:
                await page.evaluate("(d) => window.__tt.setDebug(d)", action.get("debug"))

            ops = await page.evaluate(
                """([ch, act]) => ({[ch]: window.__tt.inputs(ch, act)})""",
                [args.channel, action],
            )
            await apply_ops(page, ops, held)

            if log:
                log.write(json.dumps({"tick": tick, "t": snap["t"], "round": snap["round"],
                                      "tanks": snap["tanks"], "projectiles": snap["projectiles"],
                                      "walls": snap["walls"], "map": snap["map"],
                                      "maze": snap.get("maze"), "action": action}) + "\n")
            if args.shots and time.time() >= next_shot:
                await page.screenshot(path=os.path.join(args.shots, "f%04d.png" % shot_i))
                shot_i += 1
                next_shot = time.time() + args.shot_every

            tick += 1
            dt = time.time() - t0
            if dt < period:
                await asyncio.sleep(period - dt)

        for k in list(held):
            await page.keyboard.up(k)
        if args.shots:
            await page.screenshot(path=os.path.join(args.shots, "final.png"))
        await pol.stop()
        if args.watch or args.overlay:
            await page.evaluate("() => window.__tt.overlay(false)")
        if own_browser:
            if args.video and ctx is not None:
                await ctx.close()      # flushes the recording to disk
            await browser.close()
        else:
            await browser.close()  # disconnects; your Chrome keeps running

    if log:
        log.close()

    wins = results.count("win")
    print("\n=== %s vs AI: %d/%d wins (%.0f%%), %d losses, %d draws ==="
          % (pol.name, wins, len(results), 100.0 * wins / max(1, len(results)),
             results.count("loss"), results.count("draw")))
    avg = sum(pol.latency) / len(pol.latency) if pol.latency else 0.0
    print("ticks %d, overruns %d, avg %.1f ms%s"
          % (tick, pol.overruns, avg, "  ERR: " + pol.err if pol.err else ""))


if __name__ == "__main__":
    asyncio.run(main())
