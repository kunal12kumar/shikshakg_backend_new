# Phase 7.4 summary — a practice test aimed at what each student needs

Branch `phase/7-analytics` · 2026-10-01 · technical details in [`PHASE_7_4_REPORT.md`](PHASE_7_4_REPORT.md).

## What was done

- **"Adaptive practice":** one request builds a test tailored to the student, from questions that are already approved. Nothing is written by AI on the spot, so the test is ready immediately.
- **How it picks:**
  - First, mistakes that are overdue for revision (at most 30 % of the test).
  - Then the topics where the student is weakest *and* the exam cares most (weak means a low mastery score from 7.2; a topic not yet practised counts as "unknown", not "weak").
  - Up to 5 topics, with the number of questions per topic split in proportion to need.
  - Inside a topic, questions one step harder than the student's current level come first. A student who is weak in a topic gets medium questions; a strong one gets hard.
  - If a topic has too few questions, the leftover places go to the next-weakest topics.
- **It explains itself:** the answer lists every topic with the student's mastery, the topic's weight, the difficulty aimed at, how many questions were planned and found. The same reasoning is saved with the test.
- **Same allowance as other AI practice:** one unit of the paid student's daily allowance or the free student's monthly one. If no suitable questions exist, nothing is charged. Pressing the button twice, or retrying, gives the same test and charges once.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | I needed the existing "which approved questions may this student see" logic, which was private to the AI-practice code. | Made four of its helpers public (a rename, no behaviour change) rather than copying them, so both features always follow the same access rules. |
| 2 | An adaptive request and an ordinary AI-practice request could share an idempotency key and silently skip the charge. | Gave adaptive requests their own namespace for the quota key. |
| 3 | A search that finds nothing must not eat the student's allowance. | The charge and the search happen in one transaction; no questions means an error and the charge rolls back (tested). |
| 4 | A tiny test bank made one topic run dry. | Added the spill-over rule: unmet places pass to the next topics in priority order (tested). |
| 5 | Two lint/type complaints (a shadowed variable, a decimal division). | Fixed without silencing the checks. |

## Not finished or not verified

- **Nobody has shown it helps students learn.** The 30 %, top-5, "one step harder" and the 40 / 70 level cut-offs are my starting guesses, and the mastery score underneath is uncalibrated too.
- **The question's difficulty is the label authors gave it**, not yet the difficulty measured from students' answers (7.1 collects that).
- **Exam topic weights are empty in the development data**, so the "exam cares more" part is proven by unit tests only, not an end-to-end run.
- **Small real question bank:** with few questions per topic, the test is often filled by the spill-over rule.
- **Two requests with different keys can overlap in questions.**
- Not load-tested.
