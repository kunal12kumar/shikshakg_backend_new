# Phase 8.2 summary — fast, fresh recommendations, and a way for students to say "not for me"

Branch `phase/8-recommendations` · 2026-10-02 · technical details in [`PHASE_8_2_REPORT.md`](PHASE_8_2_REPORT.md).

## What was done

- **A short memory for the list.** The "what next?" list is remembered for 5 minutes per student, so reopening the screen is instant and does no database work on the course, test or product tables.
- **The memory is wiped the moment something changes**, so the list never contradicts what the student just did:
  - their test was analysed,
  - they finished a lecture (a new notice is sent, once per lecture),
  - they bought, were granted or lost access (a new notice from every place that changes access),
  - they gave feedback.
  A change made without a notice (for example, staff publishing a course) shows up within the 5 minutes.
- **If the memory service is down, everything still works,** just without the speed-up.
- **Feedback buttons.** The app can tell us a recommendation was tapped or dismissed. A dismissed item is hidden for a week. The first answer counts, and no one can send feedback for someone else's list.
- **Housekeeping.** The same student opening the screen twice at once no longer writes duplicate "what was shown" records, every list served leaves one log line, and records older than 180 days are deleted nightly.
- **A real test of the key promise:** a student sees a locked lecture as a "buy" prompt; an admin grants access; the old list is still shown until the notice is processed; then the same lecture appears as open with its real link.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | Wiping many remembered lists by searching for keys is slow and racy. | Each student has a counter; every remembered list carries the counter value it was made under, and bumping the counter retires all of them at once. |
| 2 | A list being built while the student does something could overwrite the wipe with stale data. | The counter is read before building and stored with the list, so such a list is already out of date when it arrives. A test replays that exact interleaving. |
| 3 | Access can change in three different places (purchase, admin grant, admin revoke). | One shared notice, published in the same database step as the change, from all three. |
| 4 | Lecture progress is saved every few seconds; a notice per save would be noise. | The notice is sent only the first time a lecture becomes complete. |
| 5 | **My working environment broke mid-way: Docker Desktop was off**, so the database was unreachable. | I wrote the database-free code and tests first (cache rules, event wiring), then restarted Docker from the command line and ran the rest. Nothing was lost. |
| 6 | Some test code I wrote was untidy (leftover scaffolding). | Cleaned it before it ran; all 22 new tests passed first time. |

## Not finished or not verified

- **Up to 5 minutes of staleness** for changes that send no notice (publishing content, price changes, access that simply expires).
- **Many simultaneous first requests each compute the list** (they do share one record); not load-tested.
- **Dismissing one locked "buy" prompt hides the next locked prompt of the same kind** for a week.
- **Feedback is collected but not used yet.** The ordering is still my hand-set scores and nothing shows it helps students.
- The 180-day record retention is a placeholder.
