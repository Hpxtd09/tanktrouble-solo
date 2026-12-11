# Policy protocol

A policy is an executable. The driver starts it once, then one line in, one line out
per tick. Anything that can read stdin and write stdout can be a policy: Python, Node,
a compiled binary.

## Observation (driver → policy)

```json
{
  "type": "obs",
  "tick": 412,
  "t": 21.37,
  "round": "rc-1e5f-8",
  "reset": false,
  "you": {
    "id": "22990530",
    "channel": "mouse",
    "canReverse": true,
    "x": 300.5, "y": 500.0,
    "rot": 6.14,
    "alive": true,
    "hp": 1
  },
  "tanks": [
    {"id": "22990530", "x": 300.5, "y": 500.0, "rot": 6.14, "alive": true, "hp": 1},
    {"id": "6148530",  "x": 810.0, "y": 240.0, "rot": 1.02, "alive": true, "hp": 1}
  ],
  "projectiles": [
    {"id": "s17", "x": 640.0, "y": 300.0, "vx": 340.0, "vy": -12.0,
     "owner": "6148530", "age": 0.83}
  ],
  "walls": [[0, 0, 200, 20], [0, 0, 20, 400]],
  "map": {"x0": -8, "y0": -8, "x1": 2008, "y1": 1208},
  "maze": {
    "width": 10, "height": 6, "tile": 200, "x0": 0, "y0": 0,
    "present": [[true, true, false]]
  },
  "scores": {"22990530": {"kills": 0, "deaths": 0}}
}
```

- `reset` is `true` on the first observation of a new round; clear per-round state.
- `rot` is the tank's facing: the direction it drives. **The barrel is at
  `rot - π/2`** and shells leave along the barrel. Aim in facing space, then convert.
- `walls` are segments `[x0, y0, x1, y1]`, axis-aligned. The maze is on a 100/200 unit
  grid; `maze.present[i][j]` says whether tile `(i, j)` exists (i.e. is not solid).
- Shells have no radius in the snapshot; the game's hit radius is ~34 u.
- `scores` is whatever the scoreboard says. **Do not decide who won from it**: in
  local games the ids do not reliably match tanks. Use `tanks[].alive`.

## Action (policy → driver)

```json
{"heading": 1.5708, "throttle": 1, "fire": true}
```

- `heading` — absolute facing in radians (same space as `you.rot`). The driver turns
  the tank toward it as fast as the game allows; it does not teleport.
- `throttle` — `1` forward, `0` coast, `-1` reverse.
- `fire` — request a shot. The game itself decides whether the barrel is loaded; a
  request while unloaded is a no-op. The adapter usually also checks that the barrel
  actually points where you want before clicking, because a mouse-channel shot is
  fired by clicking the cursor position.

One line out per line in. If the policy exceeds the think budget its previous action
is reused and an overrun is counted. If it exits, the error is reported and the
previous action is held.

## Multi-tick state

Keep any state you need inside the policy process; the driver sends no history beyond
the current snapshot. `reset: true` is the only signal that the world changed
underneath you.

## Writing one

The shortest useful policy:

```python
import json, sys, math

for line in sys.stdin:
    obs = json.loads(line)
    if obs.get("type") == "end":
        break
    me = obs["you"]
    if me["alive"]:
        target = min((t for t in obs["tanks"] if t["id"] != me["id"]),
                     key=lambda t: math.hypot(t["x"] - me["x"], t["y"] - me["y"]))
        heading = math.atan2(target["y"] - me["y"], target["x"] - me["x"])
        print(json.dumps({"heading": heading, "throttle": 1, "fire": False}), flush=True)
    else:
        print(json.dumps({"heading": me["rot"], "throttle": 0, "fire": False}), flush=True)
```

Always `flush=True` (or an unbuffered stdout): the driver is waiting on that line.
