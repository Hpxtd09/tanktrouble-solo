# TankTrouble Solo Lab

Experiments in driving a [TankTrouble](https://www.tanktrouble.com/) tank with code,
**in local single-player games only** — against the game's own AI, or in an offline
shell-dodging simulator.

There are three things in here:

1. **Python autopilot vs the built-in AI.** A Playwright driver opens a 1-player
   "Local game", reads ground truth out of the running page, feeds it to a policy
   subprocess and applies the policy's answer as real mouse/keyboard input.
2. **In-page JS autopilot.** `js/autopilot.js` is a self-contained bundle that can be
   pasted into the browser console on the game page and drives the tank from inside
   the page, with an overlay that draws the predicted shell paths.
3. **Dodge training ground.** `scripts/dodge_train.py` is a pure Python simulator:
   drop N shells into a real arena and try to survive 60 s. Survive and the shell
   count goes up by 5; die and the same count is retried.

Nothing here talks to an online room. Everything is local, offline experimentation.

![in-page autopilot overlay](assets/overlay.png)

> Fan project, not affiliated with or endorsed by TankTrouble. No game assets are
> redistributed; the scripts drive the game running in your own browser.

## Quick start

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python3 -m playwright install chromium
```

### 1. Watch a policy play the built-in AI

```bash
# headful window, live overlay of what the policy is thinking
python3 scripts/solo.py --policy policies/hunter.py --rounds 5 --watch

# headless, record a video, write a JSONL replay
python3 scripts/solo.py --policy policies/hunter.py --rounds 2 \
        --video ./video --log /tmp/solo.jsonl
```

`solo.py` scores every round as win / loss / draw **from the tank's `alive` flag**,
not from the scoreboard: the scoreboard's player ids do not line up with the tanks in
a local game and silently produced fake win rates during development.

### 2. Paste the autopilot into the page

Open the game, start **1 player → mouse → Local game**, wait for the countdown, then
paste the whole of `js/autopilot.js` into the console. It starts by itself after
1.5 s and draws:

```js
__auto.status()   // {running, pid, round, ticks, shots, mode, ...}
__auto.stop()
__auto.start()
```

See [docs/IN_PAGE_AUTOPILOT.md](docs/IN_PAGE_AUTOPILOT.md) for the details and the
common "nothing happens" cases.

### 3. Dodge training ground

```bash
python3 scripts/dodge_train.py --bullets 100 --step 5 --seconds 60 --tries 3
```

By default it builds an arena from a recorded game if `--log` points at one,
otherwise it synthesises a maze. To use a real arena, record one first:

```bash
python3 scripts/solo.py --policy policies/hunter.py --rounds 1 --log /tmp/solo.jsonl
python3 scripts/dodge_train.py --bullets 100 --log /tmp/solo.jsonl
```

Current results are in
[reports/dodge_training.md](reports/dodge_training.md).

## Layout

| Path | What it is |
|---|---|
| `scripts/driver.py` | page driver: inject adapter, snapshot, apply actions, policy RPC |
| `scripts/solo.py` | 1-player local game vs the built-in AI, scored by `alive` |
| `scripts/dodge_train.py` | offline shell-dodging simulator + death reports |
| `scripts/replay.py` | replay a recorded JSONL game through a policy, offline |
| `scripts/make_viewer.py` | turn recorded dodge runs into one self-contained HTML player |
| `scripts/test_auto.py` | headless smoke test for the in-page JS autopilot |
| `scripts/measure_dynamics.py` | fit acceleration / drag / top speed from a live game |
| `scripts/measure_turn.py` | fit turn rate and acceleration from scripted phases |
| `js/adapter.js` | in-page adapter: `TT.snapshot()`, `TT.inputs()`, `TT.track()`, overlay |
| `js/autopilot_core.js` | in-page policy (the interesting part) |
| `js/autopilot.js` | `adapter.js` + `autopilot_core.js` bundle, for console pasting |
| `policies/*.py` | Python policies speaking the JSON-lines protocol |
| `docs/` | architecture, protocol, measurements, in-page guide |
| `reports/` | generated training reports |

## How it works

The game runs in Chromium. `js/adapter.js` is injected into the page and exposes the
live Phaser state through a small API (`window.__tt`). The Python driver pulls a
snapshot every tick, ships it to a policy process over stdin as one JSON line, reads
one action line back, and applies that action as a real DOM input event — mouse
position for steering, a key press for firing. With `--hz 20` that is a 50 ms control
loop; the adapter itself samples the physics at 4 ms so shell tracks do not alias.

Policies are plain executables, one line of JSON in, one line out:

```json
{"heading": 1.57, "throttle": 1, "fire": true}
```

See [docs/POLICY_PROTOCOL.md](docs/POLICY_PROTOCOL.md) for the full observation schema,
and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the pieces and why they are
shaped that way.

## What the measurements say

Short version, all measured on the live game (details and caveats in
[docs/MEASUREMENTS.md](docs/MEASUREMENTS.md)):

- The tank turns at ~5.8 rad/s and tops out around 330 u/s (reverse ~300).
  The first version of the planner used numbers roughly 2x off in both directions.
- Shell prediction error grows roughly linearly: 8 u at 0.1 s, 24 u at 0.4 s, 58 u
  at 1.0 s (p90 207 u). Threat windows longer than ~1 s are not trustworthy.
- Against the built-in AI the Python policy wins roughly half its rounds, with a very
  wide spread between batches (small samples, 10–50 rounds). Dodging, not aiming, is
  the bottleneck: most deaths happen while the tank is already in dodge mode, and a
  large share of them are its own bounced shell coming home.
- The 100-shell training ground is survivable with fair spawns (new shells must not
  start already aimed at the tank): 5 seeds survived 60 s at 100 shells, and 105
  shells survived too. With unfair spawns it is not — the shell flux physically
  exceeds the arena area.

## Limitations

- The in-page JS autopilot is a port of the Python policy and is somewhat weaker.
- Long bank shots still occasionally kill their owner; `selfDanger()` in
  `js/autopilot_core.js` rejects shots whose trajectory returns within 64 u of the
  predicted own position, but the prediction is only as good as the wall model.
- The local game camera shows the whole arena, so recorded video of a solo match is
  zoomed out. Crop it if you want a close-up.
- Linux/Chromium is what this was developed against. Anything Playwright supports
  should work, but the menu click coordinates assume a 1280x900 viewport.

## License

MIT. See [LICENSE](LICENSE).
