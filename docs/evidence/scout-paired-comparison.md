# Scout fix: paired outcome comparison

This note adds a per-game comparison to the earlier aggregate report. The earlier report is unchanged: [night-watch-showdown.md](https://github.com/alejandro-publius/cowboys-vs-wizards/blob/483a0bf755c4ccb838f7004443e9b29502ab5ed2/docs/evidence/night-watch-showdown.md) in the game repository.

## The pair

| | Game commit |
|---|---|
| Before | `a9aa8280e574bd662405bfe60454db5a81466afd` |
| After (Scout fix) | `3dd47f1fb668f1b42edd72b50c898a0b1e622d74` |

Both seats were played by the default `playTurn` level-2 bot. Seeds 0–999 gave 1,000 deals, and each deal was played with each faction opening, so each revision played 2,000 games. Both revisions used the same deals.

## Aggregate results (earlier report, unchanged)

- Candidate rule tests: 318 passed.
- Cowboy wins: 1,185 → 1,188 of 2,000.
- First-player wins: 1,149 → 1,142 of 2,000.
- Draws: 0 → 0.
- Night Watch verdict: steady at a 10 pp threshold.

## Per-game comparison

The coordinator compared the winner of every game across the two revisions. The outcome stream reproduced the totals above.

- Changed games: 23 of 2,000, on 23 different deals. No deal changed in both openings.
- By opening: 14 changed games had the Cowboys moving first, and 9 had the Wizards moving first.
- Example: seed 72 with the Cowboys opening was a Cowboy win before the fix and a Wizard win after it.

Other recorded examples are seeds 88 and 118 (Cowboy opening, Cowboy → Wizard), seed 89 (Cowboy opening, Wizard → Cowboy) and seed 121 (Wizard opening, Wizard → Cowboy). The net change is small because flips run in both directions.

## Scope

The sample is 2,000 game pairs: 1,000 deals on seeds 0–999, each played from both openings on both revisions, with the default `playTurn` level-2 bot in both seats. No human games were measured. The aggregate results come from the [earlier report](https://github.com/alejandro-publius/cowboys-vs-wizards/blob/483a0bf755c4ccb838f7004443e9b29502ab5ed2/docs/evidence/night-watch-showdown.md). The two commits differ only in `src/game/showdown/rules.js` and `tests/game/showdown-fair-bot.test.js`, so the 23 flips are attributable to that change for this bot and these deals only. They say nothing about other bots, other seeds or human play. This comparison does not add a native schedule and does not test an installed UI.

## Reproduce

Run these from the root of the standalone Night Watch app, using Node and Python 3. Set `NIGHT_WATCH_GAME_CHECKOUT` to the absolute path of a `cowboys-vs-wizards` checkout that contains both commits:

```sh
python3 backend/server.py evaluate --repo "$NIGHT_WATCH_GAME_CHECKOUT" \
  --baseline a9aa8280e574bd662405bfe60454db5a81466afd \
  --candidate 3dd47f1fb668f1b42edd72b50c898a0b1e622d74 \
  --mode showdown --first-seed 0 --count 1000 --threshold 10 --out receipt.json
```

`evaluate` reruns the rule tests and both bots on every deal and writes a fresh receipt. It does not change saved Night Watch settings or history.

To check the paired receipt offline:

```sh
python3 backend/server.py verify --receipt docs/evidence/scout-paired-receipt.json
```

`verify` does not play any games. It checks that the receipt is internally consistent. To confirm the results themselves, rerun `evaluate`.

## Records

- Earlier aggregate report: [night-watch-showdown.md](https://github.com/alejandro-publius/cowboys-vs-wizards/blob/483a0bf755c4ccb838f7004443e9b29502ab5ed2/docs/evidence/night-watch-showdown.md) at game commit `483a0bf`.
- Paired receipt: [scout-paired-receipt.json](scout-paired-receipt.json).
- Simulator used for the aggregate run: `showdown_sim.mjs`, SHA-256 `fb58b78a932f5b603f597a1d1db2829a444a9741e5e450633ae8a2917e0335b3`, Node v26.0.0.
- Runner used for the per-game control: SHA-256 `39732c644326a841e230ae8b8d17ebddf89b46679ad8bd7ef762ce33db5988d8`.
