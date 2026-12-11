# Measurements

Everything below was measured against the live game in a local 1-player match, not
estimated from the source or from a clone. Where a number is shaky, it says so.

## Tank dynamics

Fitted from a 100 s natural game driven by the autopilot: 5 445 (command, velocity)
samples over 1 776 driver ticks, least squares on `a = ACCEL * throttle - DRAG * v`,
with the turn rate fitted separately from heading changes.

| Quantity | Measured | First guess in the code | Note |
|---|---|---|---|
| `TURN_RATE` | ~5.8 rad/s (p90 6.7) | 5.0, earlier 3.2 | how fast the facing follows the cursor |
| `ACCEL` | ~700 u/s² | 1500 | |
| `VMAX` | ~330 u/s | 230 | |
| `VMAX_REV` | ~300 u/s | 180 | reverse is almost as fast as forward |
| `DRAG` | ~1.0 1/s | 6 | the tank coasts a long way |

The first version of the planner was wrong by roughly a factor of two in both
directions (too slow to turn, too fast to accelerate), which is why it kept picking
manoeuvres that arrived after the shell did. Fixing the constants did **not** fix the
win rate on its own; the dodging logic still needed work.

`measure_turn.py` tries to fit the same constants from scripted phases
(turn / accelerate / coast) instead of natural play. It is included for completeness,
but the phases are short enough that hitting a wall contaminates a large fraction of
the samples, so its numbers were not used.

## Shell prediction

How far the predicted shell position drifts from the real one, as a function of the
prediction horizon (median / p90, in world units):

| Horizon | 0.1 s | 0.2 s | 0.4 s | 0.6 s | 1.0 s |
|---|---|---|---|---|---|
| median | 8 | 15 | 24 | 35 | 58 |
| p90 | — | — | — | — | 207 |

Consequences:

- A threat window longer than ~1 s is not useful; the error is larger than the arena's
  corridors.
- Threat margins are time-dependent: `margin(t) = 25 + 130 t`. A fixed "within 50 u"
  test either fires constantly at long range or misses close calls.
- Velocity has to be estimated from a short track with a direction-consistency filter
  (drop steps whose direction differs by more than 0.3 rad). Plain least squares over
  a window that spans a bounce produces a velocity that never existed.

## Win rate vs the built-in AI

Local 1-player game, Python policy, scored by the tank's `alive` flag (the scoreboard
is not trustworthy — see below).

| Batch | Rounds | Wins | Losses | Win rate |
|---|---|---|---|---|
| baseline structure | 48 | 29 | 19 | 60% |
| after dynamics calibration | 39 | 21 | 18 | 54% |

Per-batch spread is large: 60%, 71%, 50% in one configuration, then 60%, 69%, 27% in
another. Treat any single batch of 10–15 rounds as noise. The honest summary is
"about half, with high variance", not "60%".

Where the deaths come from, from death reports over those batches:

- ~78–81% of deaths happen while the policy is in dodge mode. It saw the threat and
  still lost the race.
- The share of deaths with one of its own shells on the field rose from 59% to 72%
  after the dynamics change — consistent with firing more and bouncing more.

So the bottleneck is dodging, not aiming, and a non-trivial slice of it is
self-inflicted. `selfDanger()` in `js/autopilot_core.js` is the current mitigation: it
rolls a candidate shot forward for 7 s and refuses if the trajectory comes back within
64 u of where the tank is predicted to be. It is deliberately conservative and can
suppress otherwise good shots.

## Timing

- Adapter physics sampling: 4 ms. The driver control loop is 20 Hz (50 ms).
- Policy cost per tick: ~4–5 ms for the in-page JS policy, ~1–4 ms for the Python
  policies.
- Per-tick wall time: ~30 ms worst case for a single headless browser; 56–71 ms when
  two browsers share the machine. Overruns are counted and reported, so a loaded
  machine shows up in the results instead of quietly degrading them.

## Dodge training ground

Rule: N shells in the arena, survive 60 s and N goes up by 5; die and retry at N.
Fair-spawn setting: a new shell's initial trajectory must stay at least 120 u away
from the tank for the first 1.4 s (`--spawn-clear 120`).

| Shells | Seeds | Result |
|---|---|---|
| 100 | 1–5 | all survived 60.0 s, first try |
| 105 | 1 | survived 60.0 s |

Earlier versions died in ~10.5 s at 100 shells; the difference was the fair-spawn
check, not a better dodger. With `--spawn-clear 0` (unfair spawns) some seeds still
survive, which tells you the run is dominated by spawn luck.

Why 100 shells is at the edge: 100 shells × 375 u/s × 68 u hit width ≈ 2.55 × 10⁶ u²/s
of swept area, versus an arena of roughly 9.6 × 10⁵ u². The shell flux is ~2.6× the
map per second. There is no policy that makes that a safe place to stand; survival
comes from the arena's walls shadowing large regions and from shells dying on them.

Cost note from the same runs: going from 49 to 241 candidate manoeuvres in the planner
helped (100 shells: 1.5 s → 3.9 s survival); 241 → 305 → 1969 did not. A 2.0 s
lookahead was worse than 1.2 s. End-of-plan "assume stopped for 0.6 s" evaluation was
neutral at 100 shells and clearly harmful at 40, so it is off by default.

## Failure modes that produced fake numbers

- **Deciding the winner from the scoreboard.** In local games the scoreboard ids do not
  line up with the tanks; an early "85% win rate" was entirely this. Use `alive`.
- **Fixed threat windows** (1.7 s / 50 u). Either constantly in dodge or blind to real
  threats, depending on the map.
- **Re-picking a dodge direction every frame.** The tank oscillates and travels
  nowhere. Actions need hysteresis or a plan that survives a few ticks.
- **Aiming while stopped.** `throttle = 0` to line up a shot is a free kill for the
  opponent; drive while aiming (reverse if you have to).
- **Throwing away "unreasonable" shells.** Filtering shells that look impossible
  removed exactly the ones that were about to bounce back.
