#!/usr/bin/env python3
"""Trajectory tracking helpers built on the adapter's real-time capture.

The adapter samples shells every ~8 ms inside the page and reports a
least-squares velocity fitted over the samples since the shell's last bounce
(`vx`, `vy`, `samples`, `bounces` in the observation). Everything here works
from those numbers:

  * predict_path()   - forward trajectory with wall reflections, fine steps
  * closest_pass()   - how close a shell will come to a point, and when
  * aimed_at()       - is the enemy's barrel pointing at us with a clear line

Kept separate from the policies so both baseline and hunter can use it.
"""
import math

from baseline import BULLET_SPEED, step_bullet

STEP = 0.02          # prediction step; the shell is 375 u/s, so 7.5 u per step

# Measured against recorded games: the error of a predicted shell position
# grows roughly linearly with how far ahead we look (median 8u at 0.1s, 35u at
# 0.6s, 58u at 1.0s). Anything beyond that is a guess, so a shell counts as a
# threat when it passes closer than this margin at that time.
def margin(t):
    return 25.0 + 130.0 * t


def within(path, px, py):
    """(time, distance, slack) of the closest approach to a fixed point.

    `slack` is distance - margin(time): positive means comfortably clear.
    """
    best = (0.0, 1e9, 1e9)
    for t, x, y in path:
        d = math.hypot(x - px, y - py)
        if d - margin(t) < best[2]:
            best = (t, d, d - margin(t))
    return best



def predict_path(x, y, vx, vy, index, horizon, dt=STEP):
    """Positions of a shell over `horizon` seconds, reflections included."""
    out = [(0.0, x, y)]
    steps = int(horizon / dt)
    for i in range(steps):
        x, y, vx, vy = step_bullet(x, y, vx, vy, dt, index.near(x, y, 60))
        out.append(((i + 1) * dt, x, y))
    return out


def closest_pass(path, px, py):
    """(time, distance) of the shell's closest approach to a fixed point."""
    best = (0.0, 1e9)
    for t, x, y in path:
        d = math.hypot(x - px, y - py)
        if d < best[1]:
            best = (t, d)
    return best


def closest_pass_moving(path, start, direction, travel, delay, speed):
    """Closest approach while we drive along `direction` after `delay`.

    Returns (time, distance, slack, our_x, our_y) at the closest moment, where
    slack is distance minus the prediction margin for that time.
    """
    px, py = start
    left = travel
    best = (0.0, 1e9, 1e9, px, py)
    for t, x, y in path:
        if direction is not None and t > delay and left > 0:
            step = min(left, speed * STEP)
            px += math.cos(direction) * step
            py += math.sin(direction) * step
            left -= step
        d = math.hypot(x - px, y - py)
        s = d - margin(t)
        if s < best[2]:
            best = (t, d, s, px, py)
    return best


def aimed_at(me_pos, enemy, walls, tol=0.25, clear_fn=None):
    """True when the enemy's barrel points at us and nothing is in the way.

    This is the "it is about to shoot me" signal: the AI needs a clear line and
    a barrel on target, and it fires the moment it has both.
    """
    dx, dy = me_pos[0] - enemy["x"], me_pos[1] - enemy["y"]
    d = math.hypot(dx, dy)
    if d < 1:
        return False
    want = math.atan2(dy, dx)
    err = (want - enemy["rot"] + math.pi) % (2 * math.pi) - math.pi
    if abs(err) > tol:
        return False
    if clear_fn is not None:
        return clear_fn((enemy["x"], enemy["y"]), me_pos, walls)
    return True


def shell_speed(shell):
    return math.hypot(shell["vx"], shell["vy"])


def sane(shell, lo=0.6, hi=1.4):
    """Reject velocity fits that are nowhere near a real shell speed."""
    sp = shell_speed(shell)
    return BULLET_SPEED * lo <= sp <= BULLET_SPEED * hi
