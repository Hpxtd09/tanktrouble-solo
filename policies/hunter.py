#!/usr/bin/env python3
"""Hunter: an aggressive TankTrouble policy built for beating the built-in AI.

Differences from policies/baseline.py, all of them learned from replaying
recorded games (see replay.py):

  * never stand still. The recorded deaths were almost all "tank parked while a
    shell closes in": aiming used to mean throttle 0, so we were a sitting
    duck. We now keep driving while aiming and firing.
  * dodge with real movement. The old dodge rejected every manoeuvre whose
    full 120u corridor was not clear, so a tank near a wall concluded it could
    not move at all. We now measure how far each direction is actually free
    and take the best of 16 directions, forwards or in reverse.
  * shoot whenever a shell reaches the enemy and does not come back at us
    soon, instead of demanding a nine-second clean flight.

Same protocol as every other policy: one JSON action per line on stdout.

    python3 solo.py --policy policies/hunter.py --rounds 20
"""
import json
import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from baseline import (BULLET_PAD, BULLET_SPEED, DRIVE_SPEED, HIT_RADIUS, MUZZLE,  # noqa: E402
                      SAFETY_STEPS, SHOT_DT, SHOT_STEPS, TANK_PAD, TURN_RATE, Baseline,
                      WallIndex, Grid, clear, inside, norm, step_bullet)
from track import (aimed_at, closest_pass, closest_pass_moving, margin, predict_path,  # noqa: E402
                   sane, within)

THREAT_RADIUS = 50.0
DODGE_SPEED = 150.0     # measured: ~110-230 u/s once rolling
THREAT_HORIZON = 1.0     # s; beyond this the prediction error is larger than the tank
DODGE_TIME = 1.3
BODY_PAD = 30.0          # how close the tank centre may get to a wall face
FIRE_COOLDOWN = 0.4
AIM_TOL = 0.08
MIN_MUZZLE_ROOM = 55.0   # do not fire with a wall right in front of the barrel


class Hunter(Baseline):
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
        self.now = t
        me_pos = (me["x"], me["y"])
        enemies = [k for k in obs["tanks"] if k["id"] != me["id"] and k["alive"]]
        vel = self.estimate_velocity(obs["tanks"], t)
        for k in enemies:  # the adapter's high-rate fit beats our tick差分
            if "vx" in k and math.hypot(k["vx"], k["vy"]) > 1:
                vel[k["id"]] = (k["vx"], k["vy"])
        threats = self.find_threat(me_pos, obs["projectiles"], me["id"])
        self.dbg_paths = self.shell_paths(obs["projectiles"], me["id"], THREAT_HORIZON, me_pos)
        self.dbg_threats = threats
        self.dbg_shot = None
        self.mode = "nav"

        # A shot is worth taking even while running, so look for one first.
        shot = self.plan_shot(me, me_pos, enemies, vel, t) if enemies else None
        self.dbg_shot = shot
        can_fire = (t - self.last_fire) > FIRE_COOLDOWN
        # The barrel is already pointing somewhere: if a shell fired right now
        # would reach the enemy, take it instead of waiting to be perfectly
        # lined up on the planned heading.
        fire = bool(enemies and can_fire and self.shootable(me_pos, me["rot"], enemies))
        if fire:
            self.last_fire = t

        if threats:
            self.mode = "dodge"
            act = self.dodge(me, threats, walls, shot, enemies, False)
            act["fire"] = fire
            return act

        target = min(enemies, key=lambda k: math.hypot(k["x"] - me["x"], k["y"] - me["y"])) \
            if enemies else None

        # Nothing in the air yet, but the enemy's barrel is on us with a clear
        # line: it fires the moment both hold, so do not wait for the shell.
        if target is not None and aimed_at(me_pos, target, walls, 0.25,
                                          lambda a, b, w: clear(a, b, w, BULLET_PAD)):
            act = self.strafe(me, me_pos, target, walls, shot, fire)
            if act is not None:
                self.mode = "strafe"
                return act

        if shot is not None:
            self.mode = "aim"
            goal = self.engage_point(me_pos, (target["x"], target["y"]), walls)
            move_dir = math.atan2(goal[1] - me_pos[1], goal[0] - me_pos[0])
            return {"heading": shot, "throttle": self.throttle_for(me, me_pos, move_dir, shot),
                    "fire": fire}

        if self.wedged(t, me_pos) and t >= self.escape_until:
            self.escape_until = t + 0.8
            self.escape_dir = self.pick_free(
                me_pos, me["rot"] + random.choice((1.6, -1.6, 3.1)), walls)[0]
        if t < self.escape_until:
            return self.drive(me, self.escape_dir, 1)

        if not enemies:
            return {"heading": me["rot"], "throttle": self.cruise(me, me_pos, walls),
                    "fire": False}

        target = min(enemies, key=lambda k: math.hypot(k["x"] - me["x"], k["y"] - me["y"]))
        goal = self.engage_point(me_pos, (target["x"], target["y"]), walls)
        heading, ok = self.towards(me_pos, goal, walls)
        if not ok:
            return {"heading": heading, "throttle": self.cruise(me, me_pos, walls),
                    "fire": False}
        # Turning the long way round used to mean sitting still for a second,
        # which is exactly when the AI's shells arrive. Back up meanwhile.
        err = norm(heading - me["rot"])
        if abs(err) > 0.6 and self.free_run(me_pos, norm(me["rot"] + math.pi), 80.0) >= 50.0:
            return {"heading": heading, "throttle": -1, "fire": False}
        return self.drive(me, heading, 1)

    def engage_point(self, me_pos, tgt, walls):
        """Nearest tile from which the enemy is in plain sight.

        Walking straight at the enemy mostly keeps a wall between us, which is
        how we ended up spending 88% of a game without a shot.
        """
        if self.grid is None:
            return tgt
        here = self.grid.cell_of(*me_pos)
        seen = {here}
        queue = [here]
        while queue:
            cell = queue.pop(0)
            c = self.grid.center(*cell)
            if clear(c, tgt, walls, BULLET_PAD):
                return c
            for nxt in self.grid.adj.get(cell, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        return tgt

    def throttle_for(self, me, me_pos, move_dir, heading):
        """Drive towards `move_dir` while the barrel points along `heading`.

        Reverse is what makes this possible: it lets us travel one way and aim
        the other, so aiming no longer costs us our movement.
        """
        for throttle, direction in ((1, heading), (-1, norm(heading + math.pi))):
            if math.cos(direction - move_dir) > 0.3 and self.free_run(me_pos, direction, 80.0) >= 50.0:
                return throttle
        if self.free_run(me_pos, heading, 80.0) >= 50.0:
            return 1
        if self.free_run(me_pos, norm(heading + math.pi), 80.0) >= 50.0:
            return -1
        return 0

    # ---------- offence ----------
    def shootable(self, me_pos, heading, enemies):
        """Would a shell fired along `heading` right now hit and stay safe?

        A predicted hit that only just scrapes past is a miss in the real game,
        and a missed shell then bounces around the maze for eight seconds with
        our name on it - half of our recorded deaths were our own shells. So
        the aim has to survive a little wobble in every direction.
        """
        if not self.muzzle_ok(me_pos, heading):
            return False
        if self.trace_shot(me_pos, heading, enemies, SAFETY_STEPS) is None:
            return False
        ok = 0
        for off in (0.03, -0.03):
            if self.trace_shot(me_pos, heading + off, enemies, SAFETY_STEPS) is not None:
                ok += 1
        return ok >= 1

    def escape_points(self, enemy):
        """Where the enemy can be a moment from now: its tile's exits.

        Aiming at the tank itself only wins if it sits still. A shell that runs
        down the corridor the enemy must use to get away kills it either way,
        so shots are scored by how many of these points they cover.
        """
        pts = [(enemy["x"], enemy["y"])]
        if self.grid is not None:
            cell = self.grid.cell_of(enemy["x"], enemy["y"])
            for nxt in self.grid.adj.get(cell, ()):
                pts.append(self.grid.center(*nxt))
        return pts

    def kill_zone(self, me_pos, heading, enemies):
        """(hits_enemy, covered_exits, hit_time) for a shell fired along `heading`.

        The shell dies on the first tank it touches, so we walk its path and
        stop at the enemy; everything up to that point is what we deny it.
        """
        x = me_pos[0] + math.cos(heading) * MUZZLE
        y = me_pos[1] + math.sin(heading) * MUZZLE
        if inside(x, y, self.index.near(x, y, 40), BULLET_PAD):
            return 0, 0, None
        vx, vy = math.cos(heading) * BULLET_SPEED, math.sin(heading) * BULLET_SPEED
        pts = []
        for e in enemies:
            pts.extend(self.escape_points(e))
        covered, hits, hit_time = set(), 0, None
        for i in range(SHOT_STEPS):
            x, y, vx, vy = step_bullet(x, y, vx, vy, SHOT_DT, self.index.near(x, y, 60))
            for k, (px, py) in enumerate(pts):
                if math.hypot(px - x, py - y) < HIT_RADIUS:
                    covered.add(k)
                    if k == 0:
                        hits = 1
                        hit_time = (i + 1) * SHOT_DT
                        return hits, len(covered), hit_time
            # our own shell coming straight back is not a kill zone
            if i * SHOT_DT > 0.35 and math.hypot(x - me_pos[0], y - me_pos[1]) < HIT_RADIUS:
                return 0, 0, None
        return hits, len(covered), hit_time

    def plan_shot(self, me, me_pos, enemies, vel, t):
        """Heading whose shell cuts off the most of the enemy's ways out."""
        if t < self.shot_until and self.shot is not None:
            return self.shot
        self.shot_until = t + 0.15
        if self.shot is not None:
            self.last_shot = self.shot
        cands = []
        for e in enemies:
            d = math.hypot(e["x"] - me_pos[0], e["y"] - me_pos[1])
            tt = min(1.0, d / BULLET_SPEED)
            v = vel.get(e["id"], (0.0, 0.0))
            cands.append(math.atan2(e["y"] + v[1] * tt - me_pos[1],
                                    e["x"] + v[0] * tt - me_pos[0]))
            cands.append(math.atan2(e["y"] - me_pos[1], e["x"] - me_pos[0]))
        cands += [me["rot"] + k * 0.12 for k in range(-14, 15)]

        scored = []
        for h in cands:
            hits, covered, hit_time = self.kill_zone(me_pos, h, enemies)
            if hits or covered >= 2:
                # a direct hit beats a denial, and sooner beats later
                scored.append((hits * 3 + covered - (hit_time or 1.3) * 0.5, h))
        scored.sort(reverse=True)
        self.shot = None
        for _, h in scored[:4]:
            for off in (0.0, 0.04, -0.04, 0.07, -0.07):
                cand = h + off
                if self.shootable(me_pos, cand, enemies):
                    self.shot = cand
                    self.shot_keep = t + 0.45
                    return self.shot
        # A shot that was there a moment ago is usually still there once we are
        # a few degrees closer; dropping it makes the barrel dither.
        if t < getattr(self, "shot_keep", 0.0) and self.last_shot is not None:
            self.shot = self.last_shot
            return self.shot
        return None

    def muzzle_ok(self, me_pos, heading):
        x = me_pos[0] + math.cos(heading) * MUZZLE
        y = me_pos[1] + math.sin(heading) * MUZZLE
        near = self.index.near(x, y, 60)
        if inside(x, y, near, BULLET_PAD):
            return False
        # a wall right ahead sends the shell straight back into us
        for k in range(1, 4):
            px = me_pos[0] + math.cos(heading) * (MUZZLE + k * MIN_MUZZLE_ROOM / 3.0)
            py = me_pos[1] + math.sin(heading) * (MUZZLE + k * MIN_MUZZLE_ROOM / 3.0)
            if inside(px, py, self.index.near(px, py, 40), BULLET_PAD):
                return False
        return True

    def cruise(self, me, me_pos, walls):
        """Keep rolling while aiming: a moving tank is a harder target."""
        for heading in (me["rot"], norm(me["rot"] + math.pi)):
            free = self.free_run(me_pos, heading, 70.0)
            if free >= 55.0:
                return 1 if heading == me["rot"] else -1
        return 0

    # ---------- defence ----------
    def shell_paths(self, projectiles, my_id, horizon, me_pos=None):
        """Predicted trajectories of every shell worth worrying about.

        The velocities come from the adapter's high-rate capture, so the path
        starts from the current position with a fitted direction and speed; a
        shell that has just bounced gets its own fresh fit.
        """
        out = []
        for b in projectiles:
            if b["owner"] == my_id and b["age"] < 0.25:
                continue
            # a shell with no usable direction yet (just spawned) is not a threat
            if math.hypot(b["vx"], b["vy"]) < 50.0:
                continue
            if me_pos is not None and horizon < 3.0:
                # nothing further away than the shell can fly in that time
                # (plus our own uncertainty margin) can possibly reach us
                reach = BULLET_SPEED * horizon + margin(horizon) + HIT_RADIUS
                if math.hypot(b["x"] - me_pos[0], b["y"] - me_pos[1]) > reach:
                    continue
            out.append(predict_path(b["x"], b["y"], b["vx"], b["vy"], self.index, horizon))
        return out

    def find_threat(self, me_pos, projectiles, my_id):
        """Shell paths that may reach us, judged against how far ahead we look.

        A shell 1.5 s away is only predicted to within ~200 units, so it counts
        as a threat when it passes anywhere near that margin; one arriving in
        0.2 s has to be nearly on target. Using one fixed radius either misses
        the far ones or panics at every shell in the maze.
        """
        out = []
        for path in self.shell_paths(projectiles, my_id, THREAT_HORIZON, me_pos):
            t, d, slack = within(path, me_pos[0], me_pos[1])
            if t <= THREAT_HORIZON and slack < 0:
                out.append(path)
        return out

    def free_run(self, me_pos, direction, limit):
        """How far the tank centre can travel along `direction` before a wall."""
        dx, dy = math.cos(direction), math.sin(direction)
        d = 0.0
        while d < limit:
            step = 10.0 if d < limit - 10.0 else limit - d
            d += step
            x, y = me_pos[0] + dx * d, me_pos[1] + dy * d
            if inside(x, y, self.index.near(x, y, 60), BODY_PAD):
                return d - step
        return limit

    def dodge(self, me, threats, walls, shot=None, enemies=(), can_fire=True):
        """Pick the manoeuvre that keeps us furthest from every tracked shell.

        Re-planning every tick makes the tank flip between forward and reverse
        and end up going nowhere, so a manoeuvre is held for a moment as long as
        it still keeps the shells off us.
        """
        me_pos = (me["x"], me["y"])
        if self.now < getattr(self, "dodge_until", 0.0):
            heading, throttle = self.dodge_plan
            direction = heading if throttle > 0 else norm(heading + math.pi)
            travel = min(self.free_run(me_pos, direction, 150.0), DODGE_SPEED * 0.6)
            if travel >= 12.0 and self.clearance(threats, me_pos, direction, travel, 0.0) > 0.0:
                return {"heading": heading, "throttle": throttle, "fire": False}

        best = (self.clearance(threats, me_pos, None, 0.0, 0.0), me["rot"], 0)
        for k in range(16):
            direction = k * math.pi / 8
            free = self.free_run(me_pos, direction, 150.0)
            if free < 12.0:
                continue
            for throttle in (1, -1):
                heading = direction if throttle > 0 else norm(direction + math.pi)
                err = abs(norm(heading - me["rot"]))
                # turning takes time and so does getting moving from rest
                delay = max(0.0, err - 0.35) / TURN_RATE + 0.08
                travel = min(free, DODGE_SPEED * max(0.0, DODGE_TIME - delay))
                if travel < 12.0:
                    continue
                score = self.clearance(threats, me_pos, direction, travel, delay)
                if score > best[0] + 1.0:
                    best = (score, heading, throttle)

        if best[2] != 0:
            self.dodge_plan = (best[1], best[2])
            self.dodge_until = self.now + 0.25
        return {"heading": best[1], "throttle": best[2], "fire": False}

        fire = False
        if can_fire and enemies and best[2] == 0:
            fire = self.trace_shot(me_pos, me["rot"], enemies, SAFETY_STEPS) is not None
        elif can_fire and enemies and shot is not None:
            fire = abs(norm(shot - me["rot"])) < AIM_TOL
        if fire:
            self.last_fire = self.now
        return {"heading": best[1], "throttle": best[2], "fire": fire}

    def clearance(self, threats, me_pos, direction, travel, delay):
        """Worst slack over all tracked shells while we optionally drive away.

        Slack is distance minus the prediction margin, so an imminent shell that
        would miss by 60 still scores badly while a far-away one predicted to
        miss by 60 is fine.
        """
        worst = 1e9
        for path in threats:
            _, _, slack, _, _ = closest_pass_moving(path, me_pos, direction, travel,
                                                    delay, DODGE_SPEED)
            worst = min(worst, slack)
        return worst

    def strafe(self, me, me_pos, enemy, walls, shot, fire):
        """Break the enemy's line of fire before it pulls the trigger.

        The AI needs a clear line and its barrel on us; both are visible, so
        when that happens we slide sideways (keeping our own barrel on it) long
        before a shell exists to dodge.
        """
        line = math.atan2(me_pos[1] - enemy["y"], me_pos[0] - enemy["x"])
        best = None
        for side in (line + math.pi / 2, line - math.pi / 2):
            free = self.free_run(me_pos, side, 110.0)
            if best is None or free > best[0]:
                best = (free, side)
        if best[0] < 25.0:
            return None
        heading = shot if shot is not None else math.atan2(enemy["y"] - me_pos[1],
                                                          enemy["x"] - me_pos[0])
        return {"heading": heading,
                "throttle": self.throttle_for(me, me_pos, best[1], heading),
                "fire": fire}


def debug_info(bot, obs, action):
    """What the policy believes right now, for the in-browser overlay."""
    me = obs.get("you", {})
    threats = {id(p) for p in getattr(bot, "dbg_threats", [])}
    paths = []
    for p in getattr(bot, "dbg_paths", []):
        paths.append({"threat": id(p) in threats,
                      "pts": [[round(x), round(y)] for _, x, y in p[::3]]})
    shot = getattr(bot, "dbg_shot", None)
    return {"me": {"x": me.get("x", 0), "y": me.get("y", 0)},
            "heading": action.get("heading", 0.0),
            "throttle": action.get("throttle", 0),
            "fire": bool(action.get("fire")),
            "mode": getattr(bot, "mode", "?"),
            "nthreat": len(threats),
            "shot": shot,
            "tick": obs.get("tick", 0)}


def main():
    bot = Hunter()
    out = sys.stdout
    debug = os.environ.get("HUNTER_DEBUG") == "1"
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
        if debug and "debug" not in action:
            try:
                action["debug"] = debug_info(bot, msg, action)
            except Exception:
                pass
        out.write(json.dumps(action) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
