#!/usr/bin/env python3
"""Reference policy for the TankTrouble melee harness.

Ground-truth observations in, one action per line out. Priorities:
  1. dodge incoming shells (simulated forward with wall bounces),
  2. otherwise aim and shoot as soon as a line of sight exists,
  3. otherwise path through the maze towards the nearest enemy,
  4. escape when wedged against a wall.

Run it through the harness, not directly:
    python3 harness.py --policies policies/baseline.py policies/baseline.py policies/baseline.py
"""
import json
import math
import random
import sys
from collections import deque

CELL = 200           # the maze is a grid of 200x200 cells; walls sit on the grid lines
TANK_PAD = 52          # clearance a tank needs from a wall face (body is 60x80)
BULLET_PAD = 8
BULLET_SPEED = 375.0
THREAT_RADIUS = 58.0
FIRE_COOLDOWN = 0.45
MUZZLE = 46.0          # shells leave the barrel this far ahead of the tank centre
HIT_RADIUS = 34.0      # a shell this close to a tank counts as a hit
SHOT_DT = 0.06
SHOT_STEPS = 22        # ~1.3 s of shell flight while searching for a shot
SAFETY_STEPS = 45      # ~2.7 s of self-damage check: enough to catch the bounces that matter
DRIVE_SPEED = 120.0    # u/s, what the tank manages while dodging
TURN_RATE = 2.6        # rad/s
DODGE_TIME = 1.2       # seconds of manoeuvre we simulate


def norm(a):
    a = (a + math.pi) % (2 * math.pi)
    if a < 0:
        a += 2 * math.pi
    return a - math.pi


def rect_dist(p, r):
    dx = max(r[0] - p[0], 0.0, p[0] - r[2])
    dy = max(r[1] - p[1], 0.0, p[1] - r[3])
    return math.hypot(dx, dy)


def seg_hits_rect(p, q, r, pad=0.0):
    """Liang-Barsky: does segment p->q touch the (padded) rectangle r?"""
    x0, y0, x1, y1 = r[0] - pad, r[1] - pad, r[2] + pad, r[3] + pad
    dx, dy = q[0] - p[0], q[1] - p[1]
    t0, t1 = 0.0, 1.0
    for pp, qq in ((-dx, p[0] - x0), (dx, x1 - p[0]), (-dy, p[1] - y0), (dy, y1 - p[1])):
        if abs(pp) < 1e-9:
            if qq < 0:
                return False
        else:
            t = qq / pp
            if pp < 0:
                if t > t1:
                    return False
                t0 = max(t0, t)
            else:
                if t < t0:
                    return False
                t1 = min(t1, t)
    return t0 <= t1


def clear(p, q, walls, pad=0.0, strict=False):
    """Is the corridor p->q free?

    By default walls we are already hugging do not block us (that keeps a tank
    that touches a wall able to slide off it). `strict` ignores that mercy and
    is what navigation uses, so we never *plan* a route through a wall.
    """
    for w in walls:
        d = pad if strict else min(pad, min(rect_dist(p, w), rect_dist(q, w)))
        if seg_hits_rect(p, q, w, d):
            return False
    return True


def inside(x, y, walls, pad=0.0):
    return any(w[0] - pad <= x <= w[2] + pad and w[1] - pad <= y <= w[3] + pad for w in walls)


def step_bullet(x, y, vx, vy, dt, walls):
    """Advance a shell one step, reflecting off axis-aligned walls."""
    nx, ny = x + vx * dt, y + vy * dt
    hit_x = inside(nx, y, walls, BULLET_PAD)
    hit_y = inside(x, ny, walls, BULLET_PAD)
    if hit_x:
        vx, nx = -vx, x
    if hit_y:
        vy, ny = -vy, y
    if not hit_x and not hit_y and inside(nx, ny, walls, BULLET_PAD):
        vx, vy, nx, ny = -vx, -vy, x, y
    return nx, ny, vx, vy


class WallIndex:
    """Spatial hash so shell simulation only looks at nearby walls."""

    def __init__(self, walls, cell=200):
        self.cell = cell
        self.buckets = {}
        for w in walls:
            for i in range(int(w[0] // cell), int(w[2] // cell) + 1):
                for j in range(int(w[1] // cell), int(w[3] // cell) + 1):
                    self.buckets.setdefault((i, j), []).append(w)

    def near(self, x, y, pad):
        c = self.cell
        out = []
        for i in range(int((x - pad) // c), int((x + pad) // c) + 1):
            for j in range(int((y - pad) // c), int((y + pad) // c) + 1):
                b = self.buckets.get((i, j))
                if b:
                    out.extend(b)
        return out


class Grid:
    """Coarse navigation graph over the maze's square tiles.

    The arena is not a full rectangle: the adapter reports which tiles exist at
    all (`maze.present`), and absent tiles are treated as solid. Wall sprites
    still decide which neighbouring tiles are actually connected.
    """

    def __init__(self, walls, map_, maze=None):
        if maze:
            self.tile = float(maze["tile"])
            self.x0, self.y0 = float(maze["x0"]), float(maze["y0"])
            self.nx, self.ny = int(maze["width"]), int(maze["height"])
            present = maze["present"]
        else:  # fall back to the bounding box of the wall sprites
            self.tile = float(CELL)
            self.x0, self.y0 = float(map_["x0"]), float(map_["y0"])
            self.nx = max(1, int(round((map_["x1"] - map_["x0"]) / CELL)))
            self.ny = max(1, int(round((map_["y1"] - map_["y0"]) / CELL)))
            present = [[True] * self.ny for _ in range(self.nx)]

        def ok(i, j):
            if not (0 <= i < self.nx and 0 <= j < self.ny):
                return False
            if not (present[i][j] if i < len(present) and j < len(present[i]) else False):
                return False
            c = self.center(i, j)
            return not inside(c[0], c[1], walls, TANK_PAD)

        self.ok = ok
        self.adj = {}
        for i in range(self.nx):
            for j in range(self.ny):
                if not ok(i, j):
                    continue
                c = self.center(i, j)
                for di, dj in ((1, 0), (0, 1), (1, 1), (1, -1)):
                    i2, j2 = i + di, j + dj
                    if not ok(i2, j2):
                        continue
                    c2 = self.center(i2, j2)
                    if not clear(c, c2, walls, TANK_PAD):
                        continue
                    if di and dj and not (clear(c, self.center(i2, j), walls, TANK_PAD)
                                          and clear(c, self.center(i, j2), walls, TANK_PAD)):
                        continue  # no corner cutting
                    self.adj.setdefault((i, j), []).append((i2, j2))
                    self.adj.setdefault((i2, j2), []).append((i, j))

    def center(self, i, j):
        return (self.x0 + self.tile * (i + 0.5), self.y0 + self.tile * (j + 0.5))

    def cell_of(self, x, y):
        i = int(math.floor((x - self.x0) / self.tile))
        j = int(math.floor((y - self.y0) / self.tile))
        return (min(self.nx - 1, max(0, i)), min(self.ny - 1, max(0, j)))

    def path(self, src, dst):
        if src not in self.adj or dst not in self.adj:
            return []
        prev = {src: None}
        dq = deque([src])
        while dq:
            c = dq.popleft()
            if c == dst:
                break
            for n in self.adj.get(c, ()):
                if n not in prev:
                    prev[n] = c
                    dq.append(n)
        if dst not in prev:
            return []
        out, c = [], dst
        while c is not None:
            out.append(c)
            c = prev[c]
        return out[::-1]


class Baseline:
    def __init__(self):
        self.grid = None
        self.walls_key = None
        self.prev = {}
        self.prev_t = None
        self.last_fire = -10.0
        self.trail = []
        self.escape_until = 0.0
        self.escape_dir = 0.0
        self.shot = None          # cached bank-shot plan: (heading, until)
        self.shot_until = 0.0
        self.index = None

    def reset(self):
        self.prev = {}
        self.prev_t = None
        self.last_fire = -10.0
        self.trail = []

    def step(self, obs):
        if obs.get("reset"):
            self.reset()
        me = obs["you"]
        if not me["alive"]:
            return {"heading": me["rot"], "throttle": 0, "fire": False}

        walls, map_ = obs["walls"], obs["map"]
        key = tuple(tuple(round(v) for v in w) for w in walls)
        if key != self.walls_key:
            self.walls_key = key
            self.grid = Grid(walls, map_, obs.get("maze"))
            self.index = WallIndex(walls)

        t = obs["t"]
        me_pos = (me["x"], me["y"])
        enemies = [k for k in obs["tanks"] if k["id"] != me["id"] and k["alive"]]
        vel = self.estimate_velocity(obs["tanks"], t)

        threat = self.find_threat(me_pos, obs["projectiles"], me["id"])
        if threat:
            return self.dodge(me, threat, walls)

        if self.wedged(t, me_pos) and t >= self.escape_until:
            # latch one escape direction for the whole manoeuvre, otherwise we
            # re-roll it every tick and just jitter against the wall
            self.escape_until = t + 0.8
            self.escape_dir = self.pick_free(
                me_pos, me["rot"] + random.choice((1.6, -1.6, 3.1)), walls)[0]
        if t < self.escape_until:
            return self.drive(me, self.escape_dir, 1)

        if not enemies:
            return {"heading": me["rot"], "throttle": 0, "fire": False}

        target = min(enemies, key=lambda k: math.hypot(k["x"] - me["x"], k["y"] - me["y"]))
        tgt = (target["x"], target["y"])
        if clear(me_pos, tgt, walls, BULLET_PAD):
            lead_pt = self.lead(me_pos, target, vel.get(target["id"], (0.0, 0.0)))
            aim = lead_pt if clear(me_pos, lead_pt, walls, BULLET_PAD) else tgt
            heading = math.atan2(aim[1] - me["y"], aim[0] - me["x"])
            err = abs(norm(heading - me["rot"]))
            tol = min(0.22, max(0.05, math.atan2(26.0, math.hypot(tgt[0] - me_pos[0],
                                                                  tgt[1] - me_pos[1]))))
            fire = (err < tol and (t - self.last_fire) > FIRE_COOLDOWN
                    and self.safe_to_fire(me_pos, me["rot"], enemies))
            if fire:
                self.last_fire = t
            return {"heading": heading, "throttle": 0, "fire": fire}

        bank = self.bank_shot(me, me_pos, enemies, t)
        if bank is not None:
            err = abs(norm(bank - me["rot"]))
            fire = err < 0.06 and (t - self.last_fire) > FIRE_COOLDOWN
            if fire:
                self.last_fire = t
            return {"heading": bank, "throttle": 0, "fire": fire}

        heading, ok = self.towards(me_pos, tgt, walls)
        return self.drive(me, heading, 1 if ok else 0)

    # ---------- helpers ----------
    def estimate_velocity(self, tanks, t):
        vel = {}
        dt = (t - self.prev_t) if self.prev_t is not None else 0.0
        if 0.005 < dt < 0.5:
            for k in tanks:
                p = self.prev.get(k["id"])
                if p:
                    vx, vy = (k["x"] - p[0]) / dt, (k["y"] - p[1]) / dt
                    if math.hypot(vx, vy) < 500:
                        vel[k["id"]] = (vx, vy)
        self.prev = {k["id"]: (k["x"], k["y"]) for k in tanks}
        self.prev_t = t
        return vel

    def lead(self, me_pos, target, v):
        d = math.hypot(target["x"] - me_pos[0], target["y"] - me_pos[1])
        tt = min(1.2, d / BULLET_SPEED)
        return target["x"] + v[0] * tt, target["y"] + v[1] * tt

    def trace_shot(self, me_pos, heading, enemies, steps=SHOT_STEPS):
        """Simulate a shell fired along `heading`.

        Returns the time it first reaches an enemy, or None when it hits
        nothing, starts inside a wall, or comes back at us.
        """
        x = me_pos[0] + math.cos(heading) * MUZZLE
        y = me_pos[1] + math.sin(heading) * MUZZLE
        vx, vy = math.cos(heading) * BULLET_SPEED, math.sin(heading) * BULLET_SPEED
        if inside(x, y, self.index.near(x, y, 40), BULLET_PAD):
            return None  # barrel is inside a wall, the shell dies immediately
        for i in range(steps):
            x, y, vx, vy = step_bullet(x, y, vx, vy, SHOT_DT, self.index.near(x, y, 60))
            for e in enemies:
                if math.hypot(e["x"] - x, e["y"] - y) < HIT_RADIUS:
                    return (i + 1) * SHOT_DT
            if i * SHOT_DT > 0.35 and math.hypot(x - me_pos[0], y - me_pos[1]) < HIT_RADIUS:
                return None  # it would come straight back at us
        return None

    def safe_to_fire(self, me_pos, heading, enemies):
        """A shell that reaches an enemy dies there; one that misses may come
        back seven seconds later, so only fire when the long flight is clean."""
        return self.trace_shot(me_pos, heading, enemies, SAFETY_STEPS) is not None

    def bank_shot(self, me, me_pos, enemies, t):
        """Best heading whose shell reaches an enemy, bank shots included."""
        if t < self.shot_until:
            return self.shot
        self.shot_until = t + 0.2
        cands = [math.atan2(e["y"] - me_pos[1], e["x"] - me_pos[0]) for e in enemies]
        cands += [me["rot"] + k * 0.16 for k in range(-10, 11)]
        hits = []
        for h in cands:
            hit = self.trace_shot(me_pos, h, enemies)
            if hit is not None:
                hits.append((hit, h))
        hits.sort()
        self.shot = None
        for _, h in hits[:3]:
            for off in (0.0, 0.04, -0.04, 0.08, -0.08):  # refine the aim
                cand = h + off
                if self.safe_to_fire(me_pos, cand, enemies):
                    self.shot = cand
                    return self.shot
        return None

    def wedged(self, t, me_pos):
        """True when we have not moved for a second."""
        self.trail.append((t, me_pos[0], me_pos[1]))
        self.trail = [h for h in self.trail if t - h[0] <= 1.0]
        if len(self.trail) < 8:
            return False
        return math.hypot(me_pos[0] - self.trail[0][1], me_pos[1] - self.trail[0][2]) < 12

    def live_shells(self, projectiles, my_id):
        """Shells worth worrying about: everything except the one just fired."""
        out = []
        for b in projectiles:
            if b["owner"] == my_id and b["age"] < 0.25:
                continue
            if abs(b["vx"]) < 1 and abs(b["vy"]) < 1:
                continue
            out.append((b["x"], b["y"], b["vx"], b["vy"]))
        return out

    def find_threat(self, me_pos, projectiles, my_id):
        """Every shell that will come close to where we are standing."""
        out = []
        for shell in self.live_shells(projectiles, my_id):
            x, y, vx, vy = shell
            for _ in range(50):
                x, y, vx, vy = step_bullet(x, y, vx, vy, 0.05, self.index.near(x, y, 60))
                if math.hypot(x - me_pos[0], y - me_pos[1]) < THREAT_RADIUS:
                    out.append(shell)
                    break
        return out

    def pick_free(self, me_pos, heading, walls, reach=140.0):
        """Return (heading, can_drive) for the closest free direction to `heading`."""
        for strict in (True, False):
            for off in (0.0, 0.4, -0.4, 0.8, -0.8, 1.2, -1.2, 1.6, -1.6, 2.2, -2.2, math.pi):
                h = heading + off
                q = (me_pos[0] + math.cos(h) * reach, me_pos[1] + math.sin(h) * reach)
                if clear(me_pos, q, walls, TANK_PAD, strict=strict):
                    return h, True
        return heading, False

    def dodge(self, me, threats, walls):
        """Pick the manoeuvre that keeps us furthest from every threat shell.

        Each candidate is simulated forward: the tank turns at TURN_RATE until
        it points the right way (or reverses, which needs no turning) and then
        drives at DRIVE_SPEED, while the shells bounce around the maze.
        """
        me_pos = (me["x"], me["y"])
        best = (self.clearance(me_pos, threats), None, 0)
        for k in range(16):
            move_dir = k * math.pi / 8
            for throttle in (1, -1):
                heading = move_dir if throttle > 0 else norm(move_dir + math.pi)
                err = abs(norm(heading - me["rot"]))
                delay = max(0.0, err - 0.35) / TURN_RATE
                reach = DRIVE_SPEED * max(0.0, DODGE_TIME - delay)
                if reach > 20:
                    q = (me_pos[0] + math.cos(move_dir) * min(reach, 120.0),
                         me_pos[1] + math.sin(move_dir) * min(reach, 120.0))
                    if not clear(me_pos, q, walls, TANK_PAD):
                        continue
                score = self.clearance(me_pos, threats, move_dir, delay)
                if score > best[0]:
                    best = (score, heading, throttle)
        if best[1] is None:
            return {"heading": me["rot"], "throttle": 0, "fire": False}
        return {"heading": best[1], "throttle": best[2], "fire": False}

    def clearance(self, me_pos, threats, move_dir=None, delay=0.0):
        """Closest any threat shell gets to us while we optionally drive away."""
        shells = list(threats)
        px, py = me_pos
        worst = 1e9
        for i in range(int(DODGE_TIME / 0.05)):
            t = (i + 1) * 0.05
            if move_dir is not None and t > delay:
                px += math.cos(move_dir) * DRIVE_SPEED * 0.05
                py += math.sin(move_dir) * DRIVE_SPEED * 0.05
            nxt = []
            for (x, y, vx, vy) in shells:
                x, y, vx, vy = step_bullet(x, y, vx, vy, 0.05, self.index.near(x, y, 60))
                nxt.append((x, y, vx, vy))
                worst = min(worst, math.hypot(x - px, y - py))
            shells = nxt
        return worst

    def drive(self, me, heading, throttle):
        """Turn first, then drive: ploughing into walls while turning wedges us."""
        if throttle <= 0:
            return {"heading": heading, "throttle": 0, "fire": False}
        err = norm(heading - me["rot"])
        if abs(err) > 0.6:
            if me["canReverse"] and abs(err) > 2.2:
                return {"heading": norm(heading + math.pi), "throttle": -1, "fire": False}
            return {"heading": heading, "throttle": 0, "fire": False}
        return {"heading": heading, "throttle": 1, "fire": False}

    def towards(self, me_pos, goal, walls):
        direct = math.atan2(goal[1] - me_pos[1], goal[0] - me_pos[0])
        if self.grid is None:
            return self.pick_free(me_pos, direct, walls)
        path = self.grid.path(self.grid.cell_of(*me_pos), self.grid.cell_of(*goal))
        if not path:
            return self.pick_free(me_pos, direct, walls)
        for cell in reversed(path[1:]):
            c = self.grid.center(*cell)
            if clear(me_pos, c, walls, TANK_PAD, strict=True):
                return math.atan2(c[1] - me_pos[1], c[0] - me_pos[0]), True
        # Too close to a wall for any strict corridor: get back to the middle of
        # the tile we are standing in first, that is always clear.
        c = self.grid.center(*path[0])
        if math.hypot(c[0] - me_pos[0], c[1] - me_pos[1]) > 25:
            return math.atan2(c[1] - me_pos[1], c[0] - me_pos[0]), True
        nxt = self.grid.center(*path[min(1, len(path) - 1)])
        return self.pick_free(me_pos, math.atan2(nxt[1] - me_pos[1], nxt[0] - me_pos[0]), walls)


def main():
    bot = Baseline()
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
