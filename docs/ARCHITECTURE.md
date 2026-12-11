# Architecture

Five pieces, each replaceable on its own:

```
 browser page                         python process              policy process
┌──────────────────────┐   evaluate   ┌───────────────┐  JSONL   ┌──────────────┐
│ Phaser game          │◄────────────►│ driver.py     │◄────────►│ policies/*.py│
│ js/adapter.js  ──────┤  snapshot /  │ (solo.py loop)│  one     │              │
│  TT.snapshot()       │  apply input │               │  line    │              │
│  TT.inputs()         │              └───────────────┘  per tick└──────────────┘
│  TT.track() 4 ms     │
└──────────────────────┘
```

## The page side: `js/adapter.js`

The game is three Phaser instances on one page (a top item bar, a bottom icon bar and
the actual arena). The adapter finds the real one by checking that the current state
has both `tankGroup` and `gameController`, which survives window resizes and menu
changes.

It then exposes `window.__tt`:

- `snapshot()` — one synchronous read of everything the policy needs: `state`
  (`"in round"`, `"counting down"`, `"between rounds"`), the round id, `t`, all tanks
  with position / facing / `alive` / hp, all live shells with owner and age, the wall
  segments, the map bounds and the tile grid.
- `inputs(channel, action)` — turns an abstract action (`{heading, throttle, fire}`)
  into concrete DOM events. For the mouse channel it maps the desired heading onto a
  discrete grid of cursor placements around the canvas; for keyboard channels it
  emits `keydown` / `keyup` / `keypress` into the page. The adapter does not click the
  canvas directly — Phaser swallows those events — it dispatches on `#content`.
- `track()` — a 4 ms sampler that keeps a short history per shell. The driver's tick
  rate (20 Hz by default) is too coarse to estimate shell velocity reliably; the
  adapter samples the physics often enough that a track is a clean straight line
  between bounces.
- `overlay()` — draws predicted shell paths and the current decision on the game
  canvas. Useful when a policy does something stupid for reasons you cannot see.

Coordinates are game-world units. Rotation 0 points along +x, grows clockwise on
screen, and is the tank's *facing*, i.e. the direction it drives. The barrel is at
`facing - π/2`; shells leave along the barrel, not along the facing. Getting this
wrong cost a day.

## The driver: `scripts/driver.py`

A thin RPC layer:

1. launch the policy as a subprocess and do one warm-up round trip,
2. per tick: `snapshot()` → `build_obs()` → write one JSON line → read one JSON line,
3. `apply_ops()`: keyboard state is diffed against what is held, taps are pressed with
   an 80 ms hold (the game ignores a key that goes down and up inside one frame), the
   mouse is moved to the requested cursor position,
4. on overrun the previous action is kept and the overrun is counted, so a slow
   policy cannot silently buy extra compute.

`solo.py` adds the game menu flow: clear cookies → `1 player` → control scheme →
`Local game`, then wait for `state == "in round"`. After that it just runs the driver
loop and scores each round by the tank's `alive` flag.

Why the menu is scripted rather than driven by the game's own API: the page is a
sandbox, the only supported entry point is a real user clicking. Cookie-based
readiness checks (the game stores one entry per player whose controls are set) turn
out to be much more reliable than fixed sleeps.

## The policies: `policies/*.py`

Each policy is an ordinary executable: read a line of JSON from stdin, print a line of
JSON to stdout. No imports from the driver, no shared memory, no timing assumptions
beyond "answer inside the think budget". That makes them easy to run offline against
a recorded log (`scripts/replay.py`), easy to swap, and easy to write in another
language.

`baseline.py` carries the geometry kit everyone else reuses: a wall index with
nearest-segment queries, `step_bullet()` (one bounce-aware integration step), and
`inside()` for point-in-arena tests. `hunter.py` is the aggressive aim/fire policy;
`planner.py` is the receding-horizon dodger that rolls the real tank dynamics
forward; `track.py` has shell prediction and the time-dependent `margin()`.

## The in-page autopilot: `js/autopilot_core.js`

The same policy, ported to run inside the game page at 20 Hz with a 4 ms sampler. It
needs no Python at all, which is what makes the "paste into the console" demo
possible. `js/autopilot.js` is `adapter.js` + `autopilot_core.js` concatenated; build
it with `tools/build_inpage.sh`.

## The simulator: `scripts/dodge_train.py`

No browser. It reuses the real arena geometry and the same wall/step code, spawns N
shells, and rolls the tank forward at a fixed timestep with the same control model as
the live game (turn rate, acceleration, drag, reverse speed). Policies are plugged in
the same way, so a dodging idea can be tested in seconds instead of minutes.

`--spawn-clear` is the important knob: with it at 0, new shells may start already on
a collision course and the map becomes unsurvivable regardless of skill. At 120 u the
training ground measures dodging rather than luck.

## Measurements: `scripts/measure_dynamics.py`, `measure_turn.py`

Both run the autopilot in a normal game and record (command, observed velocity) pairs.
`measure_dynamics` fits `a = ACCEL*throttle - DRAG*v` plus the top speeds;
`measure_turn` drives scripted turn/accelerate/coast phases. The numbers they produce
are the constants at the top of `js/autopilot_core.js` and `policies/planner.py`.
