#!/usr/bin/env python3
"""Page driver shared by the single-player scripts.

Injects `js/adapter.js` into a local TankTrouble page, snapshots ground truth
out of it once per tick, and applies a policy's action as real browser input
(mouse motion / key presses). One policy per local player, against the game's
own AI ("Local game" with one player).

This file contains no game play logic of its own: see solo.py (matches against
the built-in AI), test_auto.py (in-page JS autopilot smoke test) and
dodge_train.py (pure simulation, no browser).

Policy protocol (JSON lines over stdin/stdout, one line each way per tick):

  driver -> policy  {"type":"obs","tick":12,"t":3.41,"round":"rc-1e5f-8",
                     "reset":false,
                     "you":{"id":"22990530","channel":"mouse",
                            "canReverse":true,
                            "x":300,"y":500,"rot":6.14,"alive":true,"hp":1},
                     "tanks":[{"id","x","y","rot","alive","hp"}, ...],
                     "projectiles":[{"id","x","y","vx","vy","owner","age"}, ...],
                     "walls":[[x0,y0,x1,y1], ...],
                     "map":{"x0","y0","x1","y1"},
                     "maze":{"width":8,"height":6,"tile":200,"x0":0,"y0":0,
                             "present":[[true, ...], ...]},   # tile (i,j) exists?
                     "scores":{"<playerId>":{"kills":0,"deaths":0}}}

  policy -> driver  {"heading": <radians, absolute>, "throttle": -1|0|1,
                     "fire": true|false}

Coordinates are game-world units (the arena is roughly 2200x1000, walls on a
100/200 grid, +y is down, rotation 0 points along +x and grows clockwise on
screen). `rot` is the tank's facing, i.e. the direction it drives; the barrel
sits at facing - 90 degrees. `reset` is true on the first observation of a new
round.

Local games only. Do not point this at an online match against real people.
"""
import asyncio
import json
import math
import os
import sys
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ADAPTER_JS = open(os.path.join(ROOT, "js", "adapter.js")).read()

CHANNELS = ["mouse", "arrows", "qwasd"]
PROBE_KEY = {"arrows": "ArrowLeft", "qwasd": "a"}
CONTROL_TO_CHANNEL = {"mouse": "mouse", "arrowKeys": "arrows", "WASDKeys": "qwasd"}

# Menu geometry of the first-visit screen (1280x900 viewport).
BTN_ONE_PLAYER = (505, 454)
BTN_LOCAL_GAME = (640, 397)
BTN_CONTROL = {"mouse": (965, 610), "arrows": (663, 628), "qwasd": (355, 610)}
KEY_HOLD_MS = 80  # the game ignores fire keys that go down and up within a frame


def norm(a):
    a = (a + math.pi) % (2 * math.pi)
    if a < 0:
        a += 2 * math.pi
    return a - math.pi


class Policy:
    """One policy subprocess speaking the JSON-lines protocol."""

    def __init__(self, path, name, channel):
        self.path, self.name, self.channel = path, name, channel
        self.proc = None
        self.player_id = None
        self.last_action = {"heading": 0.0, "throttle": 0, "fire": False}
        self.overruns = 0
        self.latency = []
        self.pending = False
        self.err = None

    async def start(self):
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, self.path,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    async def ask(self, obs, budget):
        """Send one observation, return one action (or the previous one)."""
        if self.pending:  # drain a late reply so the stream stays in sync
            try:
                await asyncio.wait_for(self.proc.stdout.readline(), timeout=budget)
            except asyncio.TimeoutError:
                return self.last_action
            self.pending = False
        t0 = time.perf_counter()
        try:
            self.proc.stdin.write((json.dumps(obs) + "\n").encode())
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            self.err = "policy died"
            return self.last_action
        try:
            line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=budget)
        except asyncio.TimeoutError:
            self.overruns += 1
            self.pending = True
            return self.last_action
        dt = (time.perf_counter() - t0) * 1000.0
        self.latency.append(dt)
        if not line:
            self.err = "policy closed stdout"
            return self.last_action
        try:
            act = json.loads(line.decode())
        except json.JSONDecodeError:
            self.err = "policy sent invalid JSON"
            return self.last_action
        if isinstance(act, dict):
            self.last_action = act
        return self.last_action

    async def warmup(self):
        """Start-up round trip so interpreter start-up does not eat the first tick."""
        obs = {
            "type": "obs", "tick": -1, "t": 0.0, "round": None, "reset": True,
            "you": {"id": self.player_id, "channel": self.channel,
                    "canReverse": True,
                    "x": 0.0, "y": 0.0, "rot": 0.0, "alive": False, "hp": 0},
            "tanks": [], "projectiles": [], "walls": [],
            "map": {"x0": 0, "y0": 0, "x1": 100, "y1": 100}, "maze": None,
            "scores": {},
        }
        await self.ask(obs, 3.0)
        self.latency.clear()
        self.overruns = 0

    async def stop(self):
        if not self.proc:
            return
        try:
            self.proc.stdin.write(b'{"type":"end"}\n')
            await self.proc.stdin.drain()
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=2)
        except asyncio.TimeoutError:
            self.proc.kill()


async def snapshot(page):
    return await page.evaluate("() => window.__tt && window.__tt.snapshot()")


async def tanks_by_id(page):
    snap = await snapshot(page)
    return {t["id"]: t["rot"] for t in (snap or {}).get("tanks", [])}


async def probe_channel(page, channel):
    """Find which tank a control channel drives (local games expose no ids)."""
    before = await tanks_by_id(page)
    if not before:
        return None
    if channel == "mouse":
        await page.mouse.move(1150, 120)
        await page.wait_for_timeout(500)
    else:
        key = PROBE_KEY[channel]
        await page.keyboard.down(key)
        await page.wait_for_timeout(400)
        await page.keyboard.up(key)
    after = await tanks_by_id(page)
    best, best_d = None, 0.0
    for pid, rot in after.items():
        d = abs(norm(rot - before.get(pid, rot)))
        if d > best_d:
            best, best_d = pid, d
    return best if best_d > 0.25 else None


async def read_assignments(page):
    """The game stores its control scheme per player in a cookie."""
    cookie = await page.evaluate("document.cookie")
    for part in cookie.split(";"):
        part = part.strip()
        if not part.startswith("inputSetAssignments="):
            continue
        raw = urllib.parse.unquote(part.split("=", 1)[1])
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return {str(pid): CONTROL_TO_CHANNEL.get(ctrl) for pid, ctrl in data.items()}
    return {}


async def build_obs(snap, policy, tick, reset):
    me = None
    for t in snap["tanks"]:
        if t["id"] == policy.player_id:
            me = t
    you = {
        "id": policy.player_id,
        "channel": policy.channel,
        "canReverse": True,
        "x": me["x"] if me else 0.0,
        "y": me["y"] if me else 0.0,
        "rot": me["rot"] if me else 0.0,
        "alive": bool(me and me["alive"]),
        "hp": me["hp"] if me else 0,
    }
    return {
        "type": "obs", "tick": tick, "t": snap["t"], "round": snap["round"],
        "reset": reset, "you": you,
        "tanks": snap["tanks"], "projectiles": snap["projectiles"],
        "walls": snap["walls"], "map": snap["map"], "maze": snap.get("maze"),
        "scores": snap["scores"],
    }


async def apply_ops(page, ops, held):
    keys, taps, cursor, clicks = {}, [], None, []
    for o in ops.values():
        keys.update(o.get("keys") or {})
        taps.extend(o.get("tap") or [])
        if o.get("cursor"):
            cursor = o["cursor"]
            if o.get("click"):
                clicks.append(o["cursor"])
    for k in set(list(held) + list(keys)):
        want = k in keys
        if want and not held.get(k):
            await page.keyboard.down(k)
            held[k] = True
        elif not want and held.get(k):
            await page.keyboard.up(k)
            held[k] = False
    for k in taps:
        # An instantaneous down/up is not seen by the game: the fire key has to
        # stay down for a frame or two before a shell leaves the barrel.
        await page.keyboard.press(k, delay=KEY_HOLD_MS)
    if cursor:
        await page.mouse.move(cursor[0], cursor[1])
    for c in clicks:
        await page.mouse.click(c[0], c[1], delay=KEY_HOLD_MS)
