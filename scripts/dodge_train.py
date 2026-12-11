#!/usr/bin/env python3
"""Dodge-only training ground.

A map-sized maze, the same tank physics and shell rules as the real game, and
a constant number of shells in the air at all times. The policy gets the same
observation format the browser adapter produces (positions every tick plus a
velocity fitted from a fast in-page sampler, emulated here), and is scored on
one thing: how long it stays alive.

    python3 dodge_train.py --bullets 100 --step 5 --seconds 60

Survive `--seconds` and five more shells go into the air; die and we go again
at the same count (up to `--tries` attempts, each with a fresh seed). Every
death is written up in death_report.md: which shell killed us, whether we saw
it coming, what we did about it and why that was not enough.
"""
import argparse
import json
import math
import os
import random
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "policies"))

from baseline import BULLET_PAD, BULLET_SPEED, HIT_RADIUS, WallIndex, inside, norm, step_bullet  # noqa: E402
from planner import ACCEL, BODY_PAD, DRAG, TURN_RATE, VMAX, VMAX_REV  # noqa: E402
from track import margin, within  # noqa: E402

CELL = 200.0
DT = 1.0 / 60.0          # physics step
POLICY_DT = 0.05         # the policy decides 20 times a second, as in the game
SHELL_LIFE = 8.0
MIN_SPAWN_DIST = 260.0
SPAWN_LOOKAHEAD = 1.4    # how far along a fresh shell's path a spawn is judged
SPAWN_CLEAR = 120.0      # a fresh shell must miss the parked tank by this much
SPAWN_ANGLES = 24        # headings tried before settling for the least-bad one


def load_maze(path, pick=0):
    """Walls and tile layout from a recorded game, or a synthetic one."""
    if path and os.path.exists(path):
        rows = [json.loads(l) for l in open(path)]
        seen, rounds = set(), []
        for r in rows:
            if r["round"] in seen:
                continue
            seen.add(r["round"])
            rounds.append(r)
        row = rounds[pick % len(rounds)]
        return row["walls"], row["map"], row.get("maze")
    walls, nx, ny = [], 8, 6
    w, h = nx * CELL, ny * CELL
    for i in range(nx + 1):
        walls.append([i * CELL - 8, -8, i * CELL + 8, h])
    for j in range(ny + 1):
        walls.append([-8, j * CELL - 8, w, j * CELL + 8])
    rnd = random.Random(7)
    for i in range(1, nx):
        for j in range(ny):
            if rnd.random() < 0.35:
                walls.append([i * CELL - 8, j * CELL, i * CELL + 8, (j + 1) * CELL])
    for j in range(1, ny):
        for i in range(nx):
            if rnd.random() < 0.35:
                walls.append([i * CELL, j * CELL - 8, (i + 1) * CELL, j * CELL + 8])
    maze = {"width": nx, "height": ny, "tile": CELL, "x0": 0, "y0": 0,
            "present": [[True] * ny for _ in range(nx)]}
    return walls, {"x0": 0, "y0": 0, "x1": w, "y1": h}, maze


class Shell:
    __slots__ = ("id", "x", "y", "vx", "vy", "born", "bounces", "hist")

    def __init__(self, sid, x, y, ang, now):
        self.id = sid
        self.x, self.y = x, y
        self.vx, self.vy = math.cos(ang) * BULLET_SPEED, math.sin(ang) * BULLET_SPEED
        self.born = now
        self.bounces = 0
        self.hist = []


class World:
    def __init__(self, walls, map_, maze, n_shells, seed,
                 spawn_clear=SPAWN_CLEAR, spawn_lookahead=SPAWN_LOOKAHEAD):
        self.walls, self.map, self.maze = walls, map_, maze
        self.index = WallIndex(walls)
        self.rnd = random.Random(seed)
        self.now = 0.0
        self.next_id = 0
        self.shells = []
        self.spawn_clear = spawn_clear
        self.spawn_lookahead = spawn_lookahead
        self.fair_fallbacks = 0
        self.spawns = 0
        self.tx, self.ty = (map_["x0"] + map_["x1"]) / 2.0, (map_["y0"] + map_["y1"]) / 2.0
        self.rot = self.rnd.uniform(-math.pi, math.pi)
        self.v = 0.0
        self.alive = True
        for _ in range(n_shells):
            self.spawn()

    # ---------- helpers ----------
    def free_spot(self):
        for _ in range(400):
            x = self.rnd.uniform(self.map["x0"] + 20, self.map["x1"] - 20)
            y = self.rnd.uniform(self.map["y0"] + 20, self.map["y1"] - 20)
            if inside(x, y, self.index.near(x, y, 40), 20):
                continue
            if math.hypot(x - self.tx, y - self.ty) < MIN_SPAWN_DIST:
                continue
            return x, y
        return self.map["x0"] + 30, self.map["y0"] + 30

    def path_miss(self, x, y, ang):
        """Closest a shell launched from (x, y) along `ang` comes to the tank.

        Spawns used to be free to point straight at the parked tank, which made
        the first seconds a lottery rather than a test of dodging. A fresh shell
        now has to miss the tank by `spawn_clear` over the next lookahead.
        """
        if self.spawn_clear <= 0:
            return 1e9
        px, py = x, y
        vx, vy = math.cos(ang) * BULLET_SPEED, math.sin(ang) * BULLET_SPEED
        best = 1e9
        for _ in range(int(self.spawn_lookahead / DT)):
            px, py, vx, vy = step_bullet(px, py, vx, vy, DT,
                                         self.index.near(px, py, 60))
            d = math.hypot(px - self.tx, py - self.ty)
            if d < best:
                best = d
        return best

    def choose_angle(self, x, y):
        if self.spawn_clear <= 0:
            return self.rnd.uniform(-math.pi, math.pi)
        start = self.rnd.randrange(SPAWN_ANGLES)
        best_miss, best_ang = -1.0, None
        for k in range(SPAWN_ANGLES):
            ang = -math.pi + ((start + k) % SPAWN_ANGLES) * 2.0 * math.pi / SPAWN_ANGLES
            miss = self.path_miss(x, y, ang)
            if miss >= self.spawn_clear:
                return ang
            if miss > best_miss:
                best_miss, best_ang = miss, ang
        self.fair_fallbacks += 1
        return best_ang

    def spawn(self):
        x, y = self.free_spot()
        ang = self.choose_angle(x, y)
        self.spawns += 1
        s = Shell(self.next_id, x, y, ang, self.now)
        self.next_id += 1
        self.shells.append(s)
        return s

    def fit(self, s):
        """Emulate the adapter: direction from the newest consistent steps."""
        h = s.hist
        if len(h) < 2:
            return 0.0, 0.0, len(h)
        dirs = []
        for i in range(len(h) - 1, 0, -1):
            dx, dy = h[i][1] - h[i - 1][1], h[i][2] - h[i - 1][2]
            dt = h[i][0] - h[i - 1][0]
            if dt <= 0 or math.hypot(dx, dy) < 0.5:
                continue
            dirs.append(math.atan2(dy, dx))
            if len(dirs) >= 5:
                break
        if not dirs:
            return 0.0, 0.0, 0
        ref = dirs[0]
        sx = sy = 0.0
        kept = 0
        for d in dirs:
            if abs(norm(d - ref)) < 0.3:
                sx += math.cos(d)
                sy += math.sin(d)
                kept += 1
        ang = math.atan2(sy, sx)
        return math.cos(ang) * BULLET_SPEED, math.sin(ang) * BULLET_SPEED, kept

    # ---------- stepping ----------
    def step_shells(self):
        for s in self.shells:
            x, y, vx, vy = step_bullet(s.x, s.y, s.vx, s.vy, DT, self.index.near(s.x, s.y, 60))
            if (vx, vy) != (s.vx, s.vy):
                s.bounces += 1
            s.x, s.y, s.vx, s.vy = x, y, vx, vy
            s.hist.append((self.now, x, y))
            if len(s.hist) > 12:
                s.hist.pop(0)
            if self.now - s.born > SHELL_LIFE:
                s.born = self.now  # recycle in place, the count stays constant
                s.x, s.y = self.free_spot()
                ang = self.choose_angle(s.x, s.y)
                self.spawns += 1
                s.vx, s.vy = math.cos(ang) * BULLET_SPEED, math.sin(ang) * BULLET_SPEED
                s.hist = []
                s.bounces = 0

    def step_tank(self, heading, throttle):
        err = norm(heading - self.rot)
        turn = max(-TURN_RATE * DT, min(TURN_RATE * DT, err))
        self.rot = norm(self.rot + turn)
        if throttle > 0:
            self.v = min(VMAX, self.v + ACCEL * DT)
        elif throttle < 0:
            self.v = max(-VMAX_REV, self.v - ACCEL * DT)
        else:
            self.v -= self.v * min(1.0, DRAG * DT)
        nx = self.tx + math.cos(self.rot) * self.v * DT
        ny = self.ty + math.sin(self.rot) * self.v * DT
        near = self.index.near(nx, ny, 60)
        if inside(nx, ny, near, BODY_PAD):
            if not inside(nx, self.ty, near, BODY_PAD):
                self.tx, self.v = nx, 0.0
            elif not inside(self.tx, ny, near, BODY_PAD):
                self.ty, self.v = ny, 0.0
            else:
                self.v = 0.0
        else:
            self.tx, self.ty = nx, ny

    def killer(self):
        best = None
        for s in self.shells:
            d = math.hypot(s.x - self.tx, s.y - self.ty)
            if best is None or d < best[0]:
                best = (d, s)
        return best

    def obs(self, tick):
        proj = []
        for s in self.shells:
            vx, vy, n = self.fit(s)
            proj.append({"id": str(s.id), "x": s.x, "y": s.y, "vx": vx, "vy": vy,
                         "samples": n, "bounces": s.bounces, "owner": "ai",
                         "age": self.now - s.born, "type": 0})
        me = {"id": "me", "channel": "mouse", "canReverse": True,
              "x": self.tx, "y": self.ty, "rot": self.rot, "alive": self.alive, "hp": 1,
              "vx": math.cos(self.rot) * self.v, "vy": math.sin(self.rot) * self.v}
        return {"type": "obs", "tick": tick, "t": self.now, "round": "sim",
                "reset": False, "you": me, "tanks": [me], "projectiles": proj,
                "walls": self.walls, "map": self.map, "maze": self.maze, "scores": {}}


class Still:
    """Control group: a tank that never moves, to calibrate the field."""

    mode = "still"
    dbg_threats = ()
    dbg_threat_ids = ()
    info = {}

    def step(self, obs):
        return {"heading": obs["you"]["rot"], "throttle": 0, "fire": False}

    def free_run(self, me_pos, direction, limit):
        return limit


def make_policy(name, args=None):
    if name == "dodger":
        from planner import Dodger
        if args is None:
            return Dodger()
        return Dodger(horizon=args.horizon, dirs=args.dirs, extend_k=args.extend_k,
                      extend_dirs=args.extend_dirs,
                      switch_steps=tuple(int(v) for v in args.switch.split(",")),
                      extra=args.extra, room_weight=args.room_weight)
    if name == "still":
        return Still()
    from hunter import Hunter
    return Hunter()


def analyse(world, bot, history, killer, path):
    """Write up one death: the shell, what we knew, what we did."""
    t = world.now
    last = history[-12:]
    d, s = killer
    sid = str(s.id)
    flagged = [h["threats"] for h in last]
    seen_for = 0
    for h in reversed(history):
        ids = h["ids"]
        seen = (sid in ids) if ids is not None else (h["threats"] > 0)
        if not seen:
            break
        seen_for += 1
    moved = math.hypot(world.tx - last[0]["x"], world.ty - last[0]["y"]) if last else 0.0
    free = [bot.free_run((world.tx, world.ty), k * math.pi / 8, 150.0) for k in range(16)]
    head_on = abs(norm(math.atan2(-s.vy, -s.vx) - math.atan2(world.ty - s.y, world.tx - s.x))) < 0.3

    infos = [h["info"] for h in history[-20:] if h["info"]]      # the last second
    info = infos[-1] if infos else {}
    surv = [i.get("survivable", -1) for i in infos]
    cands_n = info.get("cands", 0)
    stuck_for = 0
    for h in reversed(history):
        if abs(h.get("v", 0.0)) > 15.0:
            break
        stuck_for += 1
    last_ok = None
    for i, v in enumerate(surv):
        if v > 0:
            last_ok = i

    if surv and all(v == 0 for v in surv[-10:]):
        why = ("no way out for the last %.2fs: every one of the %d manoeuvres the planner "
               "rolled forward ended in a predicted hit, so the field was already too "
               "dense where we stood" % (min(len(surv), 10) * POLICY_DT, cands_n))
        if stuck_for >= 4:
            why += ("; and we had been pinned against a wall for %.2fs, which is what "
                    "took the last escape away" % (stuck_for * POLICY_DT))
    elif surv and last_ok is not None:
        why = ("not forced: %.2fs before the end the planner still had %d survivable "
               "manoeuvres out of %d, so this was a bad call or a forecast that did not "
               "hold, not an unavoidable death"
               % ((len(surv) - 1 - last_ok) * POLICY_DT, surv[last_ok], cands_n))
    elif seen_for == 0:
        why = ("the killer was never flagged: at %.2fs out its predicted path missed us, "
               "i.e. the bounce model was wrong for this shell" % (d / BULLET_SPEED))
    elif max(free) < 40:
        why = "boxed in: no direction had more than %.0fu of free run" % max(free)
    elif moved < 25:
        why = ("we saw it (%d ticks) but barely moved (%.0fu in the last 0.6s): the "
               "chosen manoeuvre was too slow or kept getting cancelled" % (seen_for, moved))
    else:
        why = ("we saw it (%d ticks) and moved %.0fu, but not enough: it needed about "
               "%.0fu sideways and the tank only manages ~%.0fu in that time"
               % (seen_for, moved, HIT_RADIUS + 10, VMAX * 0.5))

    lines = [
        "## death at %.2fs, %d shells" % (t, len(world.shells)),
        "",
        "- killer shell #%s, %.0fu away, age %.2fs, %d bounces, speed %.0f u/s, %s"
        % (s.id, d, t - s.born, s.bounces, math.hypot(s.vx, s.vy),
           "coming straight at us" if head_on else "glancing"),
        "- shells predicted to hit us if we stood still, last 12 ticks: %s" % flagged,
        "- this particular shell was flagged for %d ticks (%.2fs) before it killed us"
        % (seen_for, seen_for * POLICY_DT),
        "- we moved %.0fu in the last 0.6s at up to %.0f u/s; free run around us %.0f-%.0fu"
        % (moved, abs(world.v), min(free), max(free)),
        "- last actions (mode/throttle): %s"
        % " ".join("%s%+d" % (h["mode"][0], h["throttle"]) for h in last[-8:]),
    ]
    if surv:
        lines.append("- manoeuvres that survive the whole horizon, last second: %s" % surv)
    if info:
        if info.get("hit_by") is not None:
            lines.append("- the manoeuvre we were executing was predicted to be hit by shell "
                         "#%s after %.2fs%s"
                         % (info["hit_by"], info["hit_t"] or 0.0,
                            " - the very shell that killed us" if str(info["hit_by"]) == sid
                            else ""))
        else:
            lines.append("- the manoeuvre we were executing was predicted to survive the "
                         "horizon, so the forecast itself was wrong")
    lines += ["- **why**: %s" % why, ""]
    return "\n".join(lines)


class Recorder:
    """Per-decision-tick snapshot of the run, for the browser replay."""

    def __init__(self, walls, map_, n_shells, seed):
        self.data = {
            "shells": n_shells, "seed": seed, "dt": POLICY_DT,
            "map": map_, "walls": walls, "frames": [], "death": None,
        }

    def frame(self, world, bot, heading, throttle):
        info = dict(getattr(bot, "info", {}) or {})
        self.data["frames"].append({
            "t": round(world.now, 3),
            "me": [round(world.tx, 1), round(world.ty, 1), round(world.rot, 3),
                   round(world.v, 1)],
            "act": [round(heading, 3), throttle],
            "sh": [[round(s.x, 1), round(s.y, 1), round(s.vx, 1), round(s.vy, 1)]
                   for s in world.shells],
            "ids": [str(i) for i in getattr(bot, "dbg_threat_ids", [])],
            "sid": [str(s.id) for s in world.shells],
            "plan": [[round(x, 1), round(y, 1)] for x, y in getattr(bot, "plan_track", [])],
            "surv": info.get("survivable"),
            "th": info.get("t_hit"),
            "mode": getattr(bot, "mode", "?"),
        })

    def finish(self, world, text=None):
        self.data["t"] = round(world.now, 3)
        self.data["alive"] = world.alive
        self.data["death"] = text
        return self.data


def run_once(args, n_shells, seed, report, attempt=1, recorder=None):
    walls, map_, maze = load_maze(args.log, args.maze)
    world = World(walls, map_, maze, n_shells, seed,
                  spawn_clear=args.spawn_clear, spawn_lookahead=args.spawn_lookahead)
    bot = make_policy(args.policy, args)
    bot.walls_key = None
    tick, next_decide = 0, 0.0
    history = []
    heading, throttle = world.rot, 0
    while world.now < args.seconds:
        if world.now >= next_decide:
            obs = world.obs(tick)
            obs["reset"] = (tick == 0)
            act = bot.step(obs)
            heading = act.get("heading", world.rot)
            throttle = act.get("throttle", 0)
            if recorder is not None:
                recorder.frame(world, bot, heading, throttle)
            history.append({"t": world.now, "x": world.tx, "y": world.ty, "v": world.v,
                            "mode": getattr(bot, "mode", "?"),
                            "throttle": throttle, "fire": bool(act.get("fire")),
                            "threats": len(getattr(bot, "dbg_threats", [])),
                            "ids": (list(bot.dbg_threat_ids)
                                    if hasattr(bot, "dbg_threat_ids") else None),
                            "info": dict(getattr(bot, "info", {}) or {})})
            tick += 1
            next_decide = world.now + POLICY_DT
        world.step_tank(heading, throttle)
        world.step_shells()
        world.now += DT
        killer = world.killer()
        if killer and killer[0] < HIT_RADIUS:
            world.alive = False
            text = analyse(world, bot, history, killer, None)
            text = text.replace("## death at", "## attempt %d (seed %d): death at" % (attempt, seed), 1)
            print(text)
            report.write(text + "\n")
            report.flush()
            if recorder is not None:
                recorder.finish(world, text)
            return world.now, False
    if recorder is not None:
        recorder.finish(world, None)
    return world.now, True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bullets", type=int, default=100)
    ap.add_argument("--step", type=int, default=5)
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--policy", default="dodger", choices=("dodger", "hunter", "still"),
                    help="dodger = the rollout planner, hunter = the in-game policy, "
                         "still = a tank that never moves (control group)")
    ap.add_argument("--horizon", type=float, default=1.2,
                    help="seconds of manoeuvre the planner rolls forward")
    ap.add_argument("--dirs", type=int, default=24,
                    help="headings tried for a constant manoeuvre (x2 for reverse)")
    ap.add_argument("--extend-k", type=int, default=6,
                    help="how many of the best manoeuvres get a second leg")
    ap.add_argument("--extend-dirs", type=int, default=8,
                    help="headings tried for that second leg")
    ap.add_argument("--switch", default="6,12",
                    help="steps at which the second leg may start (0.05s each)")
    ap.add_argument("--extra", type=int, default=0,
                    help="extra steps of shell flight used to judge where a plan ends")
    ap.add_argument("--room-weight", type=float, default=0.25,
                    help="penalty for a plan that ends with nowhere to drive")
    ap.add_argument("--tries", type=int, default=8,
                    help="attempts at one shell count before we give up on it")
    ap.add_argument("--budget", type=float, default=1800.0,
                    help="wall-clock seconds for the whole session")
    ap.add_argument("--spawn-clear", type=float, default=SPAWN_CLEAR,
                    help="a fresh shell's initial path must miss the tank by this "
                         "many units (0 disables the fair-spawn rule)")
    ap.add_argument("--spawn-lookahead", type=float, default=SPAWN_LOOKAHEAD,
                    help="seconds of a fresh shell's path judged at spawn")
    ap.add_argument("--log", default=None,
                    help="recorded solo JSONL to take the real arena from")
    ap.add_argument("--maze", type=int, default=0, help="which round's maze to use")
    ap.add_argument("--report", default=os.path.join(ROOT, "reports", "dodge_training.md"))
    ap.add_argument("--record", default=None,
                    help="write a JSON replay of every attempt to this prefix")
    args = ap.parse_args()

    n = args.bullets
    best = 0
    started = time.time()
    ladder = []
    with open(args.report, "w") as report:
        report.write("# dodge training, seed %d, survive %.0fs\n\n" % (args.seed, args.seconds))
        report.write("rule: survive %.0fs and the shell count goes up by %d; die and we "
                     "go again at the same count (up to %d tries).\n\n"
                     % (args.seconds, args.step, args.tries))
        while True:
            if time.time() - started > args.budget:
                report.write("stopped: wall-clock budget of %.0fs used up\n" % args.budget)
                print("stopped: wall-clock budget used up")
                break
            lived, tries = 0.0, 0
            survived = False
            for attempt in range(1, args.tries + 1):
                tries = attempt
                t0 = time.time()
                rec = None
                if args.record:
                    walls, map_, _ = load_maze(args.log, args.maze)
                    rec = Recorder(walls, map_, n, args.seed + attempt - 1)
                t, ok = run_once(args, n, args.seed + attempt - 1, report, attempt, rec)
                if rec is not None:
                    path = "%s_%dshells_s%d_try%d.json" % (args.record, n, args.seed + attempt - 1, attempt)
                    with open(path, "w") as fh:
                        json.dump(rec.data, fh, separators=(",", ":"))
                    print("   recorded %s (%.0f kB)" % (path, os.path.getsize(path) / 1024.0))
                lived = max(lived, t)
                print("== %d shells, try %d: %s after %.1fs (sim %.1fs wall clock)"
                      % (n, attempt, "SURVIVED" if ok else "died", t, time.time() - t0))
                if ok:
                    survived = True
                    break
            ladder.append((n, tries, lived, survived))
            report.write("### %d shells: %s (best %.1fs over %d tries)\n\n"
                         % (n, "survived" if survived else "gave up", lived, tries))
            report.flush()
            if not survived:
                break
            best = n
            n += args.step

    print("\nladder (shells, tries, best survival, result):")
    for row in ladder:
        print("  %4d  %d  %6.1fs  %s" % (row[0], row[1], row[2], "survived" if row[3] else "gave up"))
    print("max shells survived for %.0fs: %d (gave up at %d)"
          % (args.seconds, best, ladder[-1][0] if ladder else n))
    with open(args.report, "a") as report:
        report.write("## ladder\n\n")
        for row in ladder:
            report.write("- %d shells: %s, best %.1fs over %d tries\n"
                         % (row[0], "survived" if row[3] else "gave up", row[2], row[1]))
        report.write("\nmax shells survived for %.0fs: %d\n" % (args.seconds, best))


if __name__ == "__main__":
    main()
