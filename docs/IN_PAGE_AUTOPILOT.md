# In-page autopilot

`js/autopilot.js` is `js/adapter.js` + `js/autopilot_core.js` concatenated into one
self-contained script. It runs entirely inside the game page: no Python, no
Playwright, no extension.

Local single-player only.

## Use it

1. Open <https://www.tanktrouble.com/> and start **1 player → mouse → Local game**.
   Wait until the countdown ends and the tank can move.
2. Open DevTools (`F12`) → **Console**.
3. The first paste is blocked by the browser ("Don't paste code..."). Type this by
   hand first and press Enter:

   ```
   allow pasting
   ```

4. Paste the whole contents of `js/autopilot.js` and press Enter.
   - The console prints `[auto] loaded; call __auto.start()`.
   - It starts by itself after 1.5 s.
   - An overlay appears in the top-left of the canvas: predicted shell paths
     (red = will hit us, orange = close call), current facing, current mode.

Controls:

```js
__auto.stop()
__auto.start()
__auto.status()
// {running, pid, round, ticks, shots, mode, nthreat, nwarn,
//  selfblock, surv, lastMs, avgMs, maxMs, error}
```

## What the overlay means

- `mode` — the state machine's current decision: `init`, `hunt`, `aim`, `dodge`.
- `nthreat` — shells predicted to hit us. `nwarn` — shells that will pass close
  (yellow lines); the policy avoids both.
- `selfblock` — shots refused by the self-hit check. A large number here with very few
  `shots` means the check is being too conservative for the current map.
- `maxMs` — worst tick time. If this is consistently above 50, the tab is being
  throttled (see below).

## Keeping it controllable

- **Keep the tab visible.** A backgrounded tab is throttled and the 50 ms control loop
  turns into a slideshow.
- Pick the **mouse** control scheme. The policy drives the mouse channel; if
  `status().error` is `no mouse player in inputSetAssignments`, the control scheme is
  wrong — go back to the menu and pick mouse.
- It only acts when `state === "in round"`. During the countdown and between rounds it
  does nothing, which is normal.
- Reloading the page removes the injection; paste again.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `[auto] loaded` but `ticks` stays 0 | The game object was not found. The page runs three Phaser instances; the adapter identifies the arena by looking for a state with `tankGroup` + `gameController`. Run `window.__game = null; __auto.stop(); __auto.start()` in the console to force a re-search. |
| `ticks` grows, tank does not move | Wrong control scheme, or the tab is in the background, or the countdown has not finished. |
| Tank moves but never fires | `selfblock` climbing: the 7 s self-hit check is refusing shots. See "known limitations" below. |
| Works, then stops after a round | It should keep running across rounds; if `running` is false, the page threw. Check the console. |
| Nothing happens at all | The game page was not in the foreground when you pasted, or the paste was truncated. Paste the file in one go. |

## Known limitations

- It is a port of the Python policy and slightly weaker than it.
- The self-hit check is a 7 s forward roll of the candidate shot against the wall
  model, rejecting anything that returns within 64 u of the predicted own position. It
  is conservative: on tight maps it suppresses shots that would have been fine.
- Firing is done by clicking the cursor position, so the barrel has to be pointed
  within a small tolerance before the click does anything useful. The policy checks
  `shootable()` first and simply does not click otherwise.
- The mouse steering is quantised: the adapter maps the desired heading onto a 9×9
  cursor grid around the canvas. With a 5.8 rad/s turn rate and a 20 Hz decision loop
  that is a 0.29 rad step, so the tank visibly overshoots while tracking a target.
  Slower loop rates make this worse, not better.

## Rebuilding the bundle

```bash
tools/build_inpage.sh
```

It concatenates `js/adapter.js` and `js/autopilot_core.js` into `js/autopilot.js` and,
if `npx terser` is available, writes `js/autopilot.min.js` too.
