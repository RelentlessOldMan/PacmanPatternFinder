# Tolerant patterns

Patterns meant to be played by hand on real or emulated machines that are not perfect: input lag, a mushy stick
or keyboard, presses that land a few frames late. They were found and checked on MAME 0.289.

Routes are the direction to leave each junction or corner (R D L U), starting from Pac-Man's start position
heading left. None of them reverses. Every video is MAME playing the route exactly on time, with a line under
the maze giving the move number, the press and the frame count. The `_screen.png` sheets are drawn on the game
graphics; the plain `.png` sheets are the same patterns drawn without them (`harness/pattern_sheet.py`).

| Levels | Folder | File | Moves / turns | Time | What it does |
|---|---|---|---|---|---|
| 5–20 | [`L5-20/`](L5-20/) | `L5-20_keep70_115.json` | 115 / 78 | 2971 frames (~50 s) | eats both fruits; leaves the corner pockets to eat by hand |
| 21+ | [`L21+/`](L21+/) | `L21_nou119.json` | 119 / 86 | 3313 frames (~55 s) | full clear, both keys, no u-turns; survives turns pressed a frame late |

## Levels 5–20: leave the corners

Videos: [level 5](L5-20/L5-20_keep70_115_level5.mp4), [level 20](L5-20/L5-20_keep70_115_level20.mp4)
(the corner dots are left to eat by hand).

![Levels 5-20 pattern](L5-20/L5-20_115_screen.png)

No single late press kills it on any level from 5 to 20; the search required that. Each turn was replayed
pressed 1–4 frames past the point where Pac-Man would corner cleanly, alone and in pairs (`harness/rank_sols.py`).
532 pairs of late presses kill, spread over moves 40–112, worst on levels 15–18. The JSON lists them.

## Levels 21+: two keys, full clear

Video: [level 21](L21+/L21_nou119_level21.mp4).

![Levels 21+ pattern](L21+/L21_nou119_screen.png)

Levels 21–255 play the same, so this covers all of them. 119 moves, 86 turns, no u-turns, about 55 s.

It was searched for to survive late presses: `search.py --history-sims` on 256 games in which each turn was
pressed 1 frame late with chance 3–4% (`harness/drift_hist.py`), so every one of them had to survive, and the
on-time game too. The chance was set from the 5–20 route: on levels 5–20 it clears nearly every game at 1–2% and
starts to fail around 3% (`harness/late_cal.py`), so that is about how late a human plays.

Checked on 200 new games per row that the search never saw (`harness/mk_late_hist.py`, `harness/death_moves.py`),
each turn pressed 1 frame late with the chance shown, against the previous 21+ route (118 moves, ~50 s):

| Chance each turn is 1 frame late | 1% | 2% | 3% | 5% | 8% |
|---|---|---|---|---|---|
| this route, games cleared of 200 | 199 | 194 | 194 | 179 | 148 |
| previous 118 | 155 | 124 | 98 | 54 | 23 |

With 5% of turns late by 1 or 2 frames it clears 145 of 200 (the 118: 31). Its few deaths are mostly at moves 82
and 90. It shares only its first 2 moves with the 118.
