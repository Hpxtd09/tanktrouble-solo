# dodge training report

rule: survive 60s and the shell count goes up by 5; die and we go again at the same count.

## fair spawn (spawn_clear=120), 5 seeds
| shells | seeds | result |
|--------|-------|--------|
| 100 | 1-5 | all SURVIVED 60.0s (1 try each) |
| 105 | 1   | SURVIVED 60.0s |

best: **105 shells survived for 60s** (test budget ran out at 105).
`spawn_clear=0` (unfair spawns) also survived 100 shells on seeds 1-2 before the
wall-clock budget stopped the run at seed 3.

## deaths
No death recorded at 100 or 105 shells with fair spawns. Earlier versions died
inside ~10.5s at 100 shells; the fix was the fair-spawn check
(`SPAWN_LOOKAHEAD=1.4`, `SPAWN_CLEAR=120`, `SPAWN_ANGLES=24`) so new shells do
not start already on a collision course.
