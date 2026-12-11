#!/usr/bin/env python3
"""Receding-horizon dodge planner.

Hunter's dodge scores a handful of straight-line escapes at a constant speed.
That is fine when a single shell is coming and the tank is already rolling,
but not in a field of a hundred shells: it ignores the time the tank needs to
turn and to accelerate, so it happily picks a manoeuvre that arrives after
the shell does, and it re-plans from scratch every tick, so it dithers
between forward and reverse and ends up going nowhere.

This planner rolls the real tank dynamics forward instead. For every
candidate command (heading x throttle) it simulates where the tank will be
for the next HORIZON seconds - turning at TURN_RATE, accelerating at ACCEL,
stopping dead against walls - and compares that against every shell's
predicted path. A candidate is judged by

  * when it would first be hit (later is better, never is best), then
  * the smallest clearance it keeps from any shell, uncertainty included.

The command is re-planned every tick; a small bonus for repeating the
previous choice stops the flip-flopping.

The physics constants are the ones measured from recorded games, and
dodge_train.py imports them so the simulator and the planner cannot drift
apart.
"""
import json
import math
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from baseline import BULLET_SPEED, HIT_RADIUS, Baseline, WallIndex, inside, norm, step_bullet  # noqa: E402

# --- measured tank dynamics (same numbers dodge_train.py simulates with) ---
TURN_RATE = 3.2        # rad/s
ACCEL = 1500.0         # u/s^2
VMAX = 230.0           # u/s forwards
VMAX_REV = 180.0       # u/s backwards
DRAG = 6.0             # 1/s, how fast we coast to a stop
BODY_PAD = 30.0        # how close the centre may get to a wall face

DT = 0.05              # one decision step
SUB = 3                # physics substeps per decision step (the game runs 60 Hz)
SUB_DT = DT / SUB
HORIZON = 1.2
N_DIRS = 24
HIT_PAD = 20.0         # a shell predicted this close counts as a hit
STILL_BONUS = 4.0      # clearance bonus for repeating the previous command
WALL_BONUS = 15.0      # clearance penalty for ending the plan hugging a wall
EXTEND_K = 6           # how many of the best constant manoeuvres get a second leg
EXTEND_DIRS = 8        # directions tried for that second leg
SWITCH_STEPS = (6, 12)  # when the second leg starts: 0.3s and 0.6s in
EXTRA = 0              # extra steps of shell flight used to judge where a plan ends;
                       # measured at 40 shells: 12 (0.6s) made it clearly worse, because
                       # the tank does not actually stand still after the plan ends
TERMINAL_WEIGHT = 0.6  # how much a shell waiting at the end of a plan costs
ROOM_WEIGHT = 0.25     # how much ending with nowhere to drive costs


def clearance_needed(t):
    """Distance a shell must keep from us to count as comfortably clear.

    Prediction error grows with how far ahead we look (median 8u at 0.1s,
    58u at 1.0s in recorded games), so the bar rises with time.
    """
    return HIT_RADIUS + 10.0 + 60.0 * t


def near_cached(index, cache, x, y, pad):
    """WallIndex.near() with a memo, since rollouts ask the same cells over and over."""
    c = index.cell
    key = (int((x - pad) // c), int((x + pad) // c), int((y - pad) // c), int((y + pad) // c))
    hit = cache.get(key)
    if hit is None:
        hit = index.near(x, y, pad)
        cache[key] = hit
    return hit


def rollout(x, y, rot, v, segs, index, cache, steps):
    """Tank positions for the next `steps` decision steps.

    `segs` is the command schedule: a list of (first_step, heading, throttle),
    each held until the next one starts.
    """
    out = []
    si = 0
    for step in range(steps):
        while si + 1 < len(segs) and segs[si + 1][0] <= step:
            si += 1
        heading, throttle = segs[si][1], segs[si][2]
        for _ in range(SUB):
            err = norm(heading - rot)
            turn = max(-TURN_RATE * SUB_DT, min(TURN_RATE * SUB_DT, err))
            rot = norm(rot + turn)
            if throttle > 0:
                v = min(VMAX, v + ACCEL * SUB_DT)
            elif throttle < 0:
                v = max(-VMAX_REV, v - ACCEL * SUB_DT)
            else:
                v -= v * min(1.0, DRAG * SUB_DT)
            nx = x + math.cos(rot) * v * SUB_DT
            ny = y + math.sin(rot) * v * SUB_DT
            near = near_cached(index, cache, nx, ny, 60)
            if inside(nx, ny, near, BODY_PAD):
                if not inside(nx, y, near, BODY_PAD):
                    x, v = nx, 0.0
                elif not inside(x, ny, near, BODY_PAD):
                    y, v = ny, 0.0
                else:
                    v = 0.0
            else:
                x, y = nx, ny
        out.append((x, y))
    return out


def shell_paths(projectiles, my_id, index, cache, steps, me_pos):
    """Predicted positions of every shell that can reach us in time: (id, path)."""
    reach = BULLET_SPEED * steps * DT + 200.0 + HIT_RADIUS
    out = []
    for b in projectiles:
        if b["owner"] == my_id and b["age"] < 0.25:
            continue
        if math.hypot(b["vx"], b["vy"]) < 50.0:
            continue  # no usable velocity fit yet
        if math.hypot(b["x"] - me_pos[0], b["y"] - me_pos[1]) > reach:
            continue
        x, y, vx, vy = b["x"], b["y"], b["vx"], b["vy"]
        pts = []
        for _ in range(steps):
            for _ in range(SUB):
                x, y, vx, vy = step_bullet(x, y, vx, vy, SUB_DT,
                                           near_cached(index, cache, x, y, 60))
            pts.append((x, y))
        out.append((b["id"], pts))
    return out


class Dodger(Baseline):
    """Dodge-only policy: the planner above, wrapped in the harness protocol."""

    def __init__(self, horizon=HORIZON, dirs=N_DIRS, extend_k=EXTEND_K,
                 extend_dirs=EXTEND_DIRS, switch_steps=SWITCH_STEPS, extra=EXTRA,
                 room_weight=ROOM_WEIGHT):
        super().__init__()
        self.steps = int(round(horizon / DT))
        self.dirs = dirs
        self.extend_k = extend_k
        self.extend_dirs = extend_dirs
        self.switch_steps = tuple(s for s in switch_steps if s < self.steps)
        self.extra = extra
        self.room_weight = room_weight
        self.cache = {}
        self.last = None
        self.info = {}
        self.dbg_threats = []
        self.dbg_threat_ids = []
        self.plan_track = []
        self.plan_segs = []

    def step(self, obs):
        if obs.get("reset"):
            self.reset()
            self.last = None
        me = obs["you"]
        if not me["alive"]:
            return {"heading": me["rot"], "throttle": 0, "fire": False}

        walls = obs["walls"]
        key = tuple(tuple(round(v) for v in w) for w in walls)
        if key != self.walls_key:
            self.walls_key = key
            self.index = WallIndex(walls)
            self.cache = {}
        self.now = obs["t"]
        self.mode = "dodge"

        me_pos = (me["x"], me["y"])
        v = self.own_speed(me)
        self.prev = {me["id"]: me_pos}
        self.prev_t = self.now
        paths = shell_paths(obs["projectiles"], me["id"], self.index, self.cache,
                            self.steps + self.extra, me_pos)
        self.dbg_threat_ids = [i for i, p in paths if self.hits_if_still(p, me_pos)]
        self.dbg_threats = [p for _, p in paths if self.hits_if_still(p, me_pos)]
        heading, throttle = self.plan(me_pos, me["rot"], v, paths)
        return {"heading": heading, "throttle": throttle, "fire": False}

    # ---------- helpers ----------
    def own_speed(self, me):
        """Signed speed along our own facing."""
        if "vx" in me:
            return me["vx"] * math.cos(me["rot"]) + me["vy"] * math.sin(me["rot"])
        prev = self.prev.get(me["id"])
        dt = self.now - self.prev_t if self.prev_t is not None else 0.0
        if prev and 0.005 < dt < 0.5:
            return ((me["x"] - prev[0]) * math.cos(me["rot"])
                    + (me["y"] - prev[1]) * math.sin(me["rot"])) / dt
        return 0.0

    def hits_if_still(self, path, me_pos):
        """Would this shell actually reach us if we never moved?"""
        for x, y in path:
            if math.hypot(x - me_pos[0], y - me_pos[1]) < HIT_RADIUS + HIT_PAD:
                return True
        return False

    def free_run(self, me_pos, direction, limit):
        """How far the tank centre can travel along `direction` before a wall."""
        dx, dy = math.cos(direction), math.sin(direction)
        d = 0.0
        while d < limit:
            step = 10.0 if d < limit - 10.0 else limit - d
            d += step
            x, y = me_pos[0] + dx * d, me_pos[1] + dy * d
            if inside(x, y, near_cached(self.index, self.cache, x, y, 60), BODY_PAD):
                return d - step
        return limit

    def _room(self, x, y):
        """Roughly how far the tank could still drive from here, any direction."""
        best = 0.0
        for k in range(8):
            a = k * math.pi / 4
            dx, dy = math.cos(a), math.sin(a)
            for dist in (40.0, 80.0, 120.0, 150.0):
                px, py = x + dx * dist, y + dy * dist
                if inside(px, py, near_cached(self.index, self.cache, px, py, 60), BODY_PAD):
                    break
                best = max(best, dist)
        return best

    def _score(self, tank, shell, cands):
        """(first hit step, soft clearance) for every candidate track.

        `shell` covers the plan horizon plus EXTRA seconds more; the tank is
        assumed to sit at the end of its plan for those extra seconds, which
        is what stops the planner from driving into a corner that looks safe
        for 1.2s and is a death trap after that.
        """
        steps = tank.shape[1]
        extra = shell.shape[1] - steps
        if extra > 0:
            still = np.repeat(tank[:, -1:, :], extra, axis=1)
            tank = np.concatenate([tank, still], axis=1)
        d = np.sqrt((tank[:, None, :, 0] - shell[None, :, :, 0]) ** 2
                    + (tank[:, None, :, 1] - shell[None, :, :, 1]) ** 2)   # (C, S, T+E)
        total = d.shape[2]
        need = np.asarray([clearance_needed((i + 1) * DT) for i in range(total)])
        soft = (d[:, :, :steps] - need[None, None, :steps]).min(axis=(1, 2))
        if extra > 0:
            term = (d[:, :, steps:] - need[None, None, steps:]).min(axis=(1, 2))
            soft = soft + TERMINAL_WEIGHT * np.minimum(term, 0.0)
        hit = (d[:, :, :steps] < HIT_RADIUS + HIT_PAD).any(axis=1)   # (C, T)
        never = ~hit.any(axis=1)
        first = np.where(hit.any(axis=1), hit.argmax(axis=1) + 1, steps + 1)

        # ending the plan wedged against a wall is how the next shell gets us
        ends = tank[:, steps - 1, :]
        for i in range(len(cands)):
            if inside(ends[i][0], ends[i][1],
                      near_cached(self.index, self.cache, ends[i][0], ends[i][1], 60),
                      BODY_PAD + 25.0):
                soft[i] -= WALL_BONUS
            soft[i] -= self.room_weight * max(0.0, 130.0 - self._room(ends[i][0], ends[i][1]))
        if self.last is not None:
            for i, segs in enumerate(cands):
                h, t = segs[0][1], segs[0][2]
                if t == self.last[1] and abs(norm(h - self.last[0])) < 0.2:
                    soft[i] += STILL_BONUS
        return first, soft, never

    def plan(self, me_pos, rot, v, paths):
        """Best command for the next tick, and what the plan costs.

        Every candidate is a whole command schedule, not just this tick's
        command: first every constant manoeuvre, then the best few are
        extended with a second leg ("go that way, then turn back"), because in
        a dense field the only survivable route usually bends.

        `paths` is a list of (shell id, predicted positions).
        """
        steps = self.steps
        x, y = me_pos
        cands = []
        for k in range(self.dirs):
            h = norm(rot + k * 2.0 * math.pi / self.dirs)
            for t in (1, -1):
                cands.append([(0, h, t)])
        cands.append([(0, rot, 0)])

        if not paths:
            self.info = {"t_hit": None, "survivable": len(cands), "cands": len(cands),
                         "shells": 0, "soft": 0.0, "hit_by": None}
            self.last = (rot, 0)
            return self.last

        shell = np.asarray([p for _, p in paths], dtype=float)     # (S, T, 2)
        tank = np.asarray([rollout(x, y, rot, v, p, self.index, self.cache, steps)
                           for p in cands], dtype=float)
        first, soft, never = self._score(tank, shell, cands)

        order = sorted(range(len(cands)), key=lambda i: (first[i], soft[i]), reverse=True)
        extra = []
        for i in order[:self.extend_k]:
            for switch in self.switch_steps:
                if switch >= steps:
                    continue
                for k in range(self.extend_dirs):
                    h = k * 2.0 * math.pi / self.extend_dirs
                    for t in (1, -1):
                        extra.append(cands[i] + [(switch, h, t)])
        if extra:
            tank2 = np.asarray([rollout(x, y, rot, v, p, self.index, self.cache, steps)
                                for p in extra], dtype=float)
            f2, s2, n2 = self._score(tank2, shell, extra)
            cands = cands + extra
            tank = np.concatenate([tank, tank2])
            first = np.concatenate([first, f2])
            soft = np.concatenate([soft, s2])
            never = np.concatenate([never, n2])

        best = max(range(len(cands)), key=lambda i: (first[i], soft[i]))
        # which shell ends the plan we are about to take, and when
        hit_by, hit_t = None, None
        if not never[best]:
            d = np.sqrt((tank[best][None, :, 0] - shell[:, :steps, 0]) ** 2
                        + (tank[best][None, :, 1] - shell[:, :steps, 1]) ** 2)   # (S, T)
            mask = d < HIT_RADIUS + HIT_PAD
            per_shell = np.where(mask.any(axis=1), mask.argmax(axis=1), steps + 1)
            s = int(per_shell.argmin())
            hit_by, hit_t = paths[s][0], float((per_shell[s] + 1) * DT)
        self.info = {
            "t_hit": None if never[best] else first[best] * DT,
            "survivable": int(never.sum()),
            "cands": len(cands),
            "shells": len(paths),
            "soft": float(soft[best]),
            "hit_by": hit_by,
            "hit_t": hit_t,
        }
        self.last = (cands[best][0][1], cands[best][0][2])
        self.plan_track = [(float(px), float(py)) for px, py in tank[best][:steps]]
        self.plan_segs = cands[best]
        return self.last


def main():
    bot = Dodger()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if msg.get("type") == "end":
            break
        try:
            action = bot.step(msg)
        except Exception as exc:  # never kill the match over a policy bug
            action = {"heading": msg.get("you", {}).get("rot", 0.0), "throttle": 0,
                      "fire": False, "error": repr(exc)}
        out.write(json.dumps(action) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
