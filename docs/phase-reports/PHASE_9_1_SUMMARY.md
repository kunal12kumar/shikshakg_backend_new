# Phase 9.1 summary — "learn this before that" between topics

Branch `phase/9-advanced-intelligence` · 2026-10-02 · technical details in [`PHASE_9_1_REPORT.md`](PHASE_9_1_REPORT.md).

## What was done

- **Topics can now have prerequisites.** For example, staff can say Algebra should be learned before Geometry. Staff set a topic's prerequisite list with one request that replaces the whole list (an empty list clears it).
- **Circles are impossible.** If someone tries to make topics depend on each other in a loop (A before B before C before A), the request is refused with a clear message that names the loop, and nothing changes. This holds even if two staff members make two edits at the same moment that would only make a loop together: one wins, the other is refused.
- **Every change is recorded** in the admin history with what the list was before and after.
- **Students can read it:** for any topic, what to learn first (in the right order, including indirect prerequisites), and what it opens up. For an exam, the whole list of syllabus topics in a sensible learning order with the links between them.
- **Ready for the next steps.** A built-in "foundation gap" check finds, for a topic, which of its prerequisites are weak or untouched, deepest foundation first. The study plan (9.2) and the smarter adaptive practice (9.3) will use it.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | A "no circles" rule cannot be written as a database rule, and two simultaneous edits could each look fine alone. | All edits take one shared lock, so the second edit sees the first; a test fires two such edits at once. |
| 2 | Topic names in the URL would be ambiguous (the same short name can exist in different subjects). | The endpoints use topic ids. |
| 3 | A long chain of prerequisites could crash a simple recursive check. | The checks are written without recursion; a 5,000-topic chain is tested. |
| 4 | Showing "learning order" needs a stable order even when several topics are equally ready. | Ties are broken alphabetically, so the same graph always gives the same order. |

## Not finished or not verified

- **Nobody has entered any prerequisites yet.** The graph starts empty, and deciding which topics depend on which is a curriculum job I cannot do for you. Until staff add some, the study plan and adaptive practice behave as they did before.
- Links are simple "before" links; there is no "strongly recommended" level and no per-exam variation.
- A link that leaves an exam's syllabus is not shown in that exam's graph.
- There is no screen-friendly "show me every link" endpoint or bulk import for staff yet.
- Two staff members editing the same topic's list at the same time: the later one wins (loops are still impossible).
