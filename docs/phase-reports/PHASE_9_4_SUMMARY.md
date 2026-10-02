# Phase 9.4 summary — hardening Phase 9

Branch `phase/9-advanced-intelligence` · 2026-10-02 · technical details in [`PHASE_9_4_REPORT.md`](PHASE_9_4_REPORT.md).

## What was done

- **Fixed a real bug that predates Phase 9.** If an app sent the same "retry key" for a plan, an adaptive test or a mistakes test for a *different exam*, it was silently handed the first exam's result. It now gets a clear "that key was already used for a different exam" error. I proved the three new tests fail without the fix and pass with it.
- **Hammered the new logic with random inputs.** 400 random study plans and 400 random readiness reports were checked for rules that must always hold: no day over the daily minutes, tasks in whole 5-minute steps, a plan that reaches the exam ends on revision, a prerequisite never scheduled after the topic that needs it, readiness scores always between 0 and 100, no overall score without real performance evidence, and every result re-derivable from what was stored. 600 random prerequisite edits never produced a loop.
- **Tested simultaneous requests.** Eight people (or one person on eight screens) opening readiness at once produce one record; ticking the same task ten times at once is safe.
- **Measured it on a million answers.** Readiness takes about 60 ms, creating a study plan about 65 ms, and loading a 20,000-link prerequisite graph about 30 ms.
- **Found and fixed one slowness from measuring.** The "foundations first" logic rebuilt its prerequisite lookup for every weak topic; it now builds it once, cutting that step from 49 to 26 ms with identical results (a test checks this on random graphs).
- **Wrote the Phase 9 roll-up** (`PHASE_9_SUMMARY.md` and `PHASE_9_REPORT.md`).

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | The retry-key bug (above), found by reviewing how the endpoints identify a replay. | Resolve the exam first, refuse a key used for another exam, test all three endpoints. |
| 2 | My first random test for readiness never actually varied one of its inputs (a quirk of how those records are built), so it was less thorough than it looked. | Rewrote it to copy-and-change the record properly. |
| 3 | The readiness snapshot write is three times slower than all the reads together and I could not tell why. | Reported honestly as measured and not explained; it is still fast enough. |
| 4 | Part of the verification happened while the computer's disk was nearly full and Docker stopped twice. | Restarted Docker, re-ran everything cleanly. I could not reproduce one cluster of test setup errors from the full disk, so I say its cause is unexplained. |

## Not finished or not verified

- Measurements are from one laptop with made-up data. No load test with the whole system running.
- The slow readiness write is not understood.
- One batch of test errors seen during the full-disk period could not be reproduced and remains unexplained.
- The random tests use fixed seeds: repeatable, not exhaustive.
