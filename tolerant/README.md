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
| 17 | [`L17/`](L17/) | `L17_nou126.json` | 126 / 96 | 3209 frames (~53 s) | full clear, both keys |
| 19–20 | [`L19-20/`](L19-20/) | `L19-20_nou111.json` | 111 / 92 | 2935 frames (~49 s) | full clear, both keys |
| 21+ | [`L21+/`](L21+/) | `L21_nou120.json` | 120 / 88 | 3278 frames (~55 s) | full clear, both keys |

The 5–20 route clears every level from 5 to 20, but on 17 and on 19–20 play the routes made for them instead: they
are full clears and forgive late presses better there.

## How they were checked

The 17, 19–20 and 21+ routes were searched for to survive late presses (`search.py --history-sims`): a few hundred
games in which turns are pressed a frame or two late at random all had to survive, along with the on-time game.

Every route was then replayed on 200 new games per column that no search ever saw (`harness/mk_late_hist.py`,
`harness/death_moves.py`). In each, every turn is pressed 1 frame late with the chance shown; in the last column
5% of turns are late, half of them by 2 frames. A game counts only if Pac-Man clears the level and no ghost ever
comes within 8 pixels. Games cleared, of 200:

| Route | Level | 1% | 2% | 3% | 5% | 8% | 5%, 1–2 frames |
|---|---|---|---|---|---|---|---|
| 5–20 | 5 | 200 | 200 | 200 | 197 | 180 | 183 |
| 5–20 | 6 | 200 | 200 | 199 | 196 | 173 | 180 |
| 5–20 | 7 | 200 | 200 | 198 | 199 | 183 | 188 |
| 5–20 | 8 | 200 | 200 | 200 | 199 | 178 | 184 |
| 5–20 | 9 | 200 | 200 | 200 | 199 | 174 | 178 |
| 5–20 | 10 | 200 | 200 | 200 | 199 | 181 | 179 |
| 5–20 | 11 | 200 | 200 | 200 | 198 | 177 | 181 |
| 5–20 | 12 | 200 | 200 | 200 | 196 | 180 | 190 |
| 5–20 | 13 | 200 | 200 | 199 | 197 | 179 | 180 |
| 5–20 | 14 | 200 | 200 | 199 | 197 | 181 | 175 |
| 5–20 | 15 | 195 | 197 | 187 | 163 | 146 | 156 |
| 5–20 | 16 | 198 | 195 | 183 | 177 | 142 | 155 |
| 5–20 | 18 | 199 | 194 | 187 | 175 | 150 | 147 |
| **17** | 17 | 200 | 200 | 200 | 200 | 195 | 196 |
| (5–20 on 17) | 17 | 198 | 192 | 187 | 177 | 146 | 161 |
| **19–20** | 19 | 200 | 200 | 200 | 198 | 198 | 195 |
| **19–20** | 20 | 200 | 199 | 199 | 199 | 194 | 190 |
| **21+** | 21 | 200 | 199 | 196 | 193 | 178 | 173 |

## Levels 5–20: leave the corners

Videos: [level 5](L5-20/L5-20_keep70_115_level5.mp4), [level 20](L5-20/L5-20_keep70_115_level20.mp4)
(the corner dots are left to eat by hand).

![Levels 5-20 pattern](L5-20/L5-20_115_screen.png)

No single late press kills it on any level from 5 to 20; the search required that. Each turn was replayed
pressed 1–4 frames past the point where Pac-Man would corner cleanly, alone and in pairs (`harness/rank_sols.py`).
532 pairs of late presses kill, spread over moves 40–112, worst on levels 15–18. The JSON lists them.

## Level 17: full clear

Video: [level 17](L17/L17_nou126_level17.mp4).

![Level 17 pattern](L17/L17_nou126_screen.png)

126 moves, 96 turns, about 53 s, both keys. The 5–20 route is weaker on levels 15–18 (see the table above); on 17 this
one clears all 200 games up to 5% late.

## Levels 19–20: full clear

Video: [level 19](L19-20/L19-20_nou111_level19.mp4).

![Levels 19-20 pattern](L19-20/L19-20_nou111_screen.png)

111 moves, 92 turns, about 49 s, both keys. The same route clears both levels.

## Levels 21+: two keys, full clear

Video: [level 21](L21+/L21_nou120_level21.mp4).

![Levels 21+ pattern](L21+/L21_nou120_screen.png)

Levels 21–255 play the same, so this covers all of them. 120 moves, 88 turns, about 55 s.
