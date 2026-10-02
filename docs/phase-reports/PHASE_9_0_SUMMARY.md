# Phase 9.0 summary — an "exam readiness" breakdown a student can trust and an engineer can check

> **Superseded 2026-10-02 (owner decision: "show only the eight components, no overall number").** The overall score, band, completeness percentage and component weights described below were removed in algorithm version 2 (migration `readiness_components_only`). The response now has the eight components, `components_with_evidence` and `components_total`. Read the overall/band/weights wording below as history.

Branch `phase/9-advanced-intelligence` · 2026-10-02 · technical details in [`PHASE_9_0_REPORT.md`](PHASE_9_0_REPORT.md). The plan for all of Phase 9 is in `docs/PHASE_9_PLAN.md`.

## What was done

- **A new endpoint, `GET /readiness?exam_slug=…`,** shows where a student stands as **eight separate measures**, each with the numbers behind it:
  syllabus covered, topic mastery (weighted by how much the exam cares about each topic), accuracy on past-year questions, mock-test results, recent accuracy, speed, how up-to-date their revision is, and whether they have recently worked on their weak topics.
- **An overall indicator and a label** (early, developing, solid, strong) are shown only when there is real evidence about how the student performs, and the response says how much of the picture it actually had ("data completeness").
- **It never predicts.** The response carries a plain statement that this is a progress indicator, not a prediction of result, rank or selection, and nothing in it estimates a chance of getting selected.
- **Missing evidence is stated, not guessed.** If a student has answered only 12 past-year questions, that measure says "12 answered, 30 needed" instead of showing a number.
- **A daily record.** The first time a student looks each day, a snapshot is saved with the exact figures it used; looking again that day updates it. A history endpoint lists one snapshot per day.
- **It can be proven.** A "verify" endpoint re-runs the calculation on the figures saved with a snapshot and says whether the result matches. A test also edits a saved result by hand and confirms the check catches it.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **A brand-new student got an overall score of 0.0.** My tests caught it: "syllabus covered" is trivially 0% for someone who has not started, and it was enough to produce an overall. | The overall is now withheld until at least one measure of actual performance exists; the coverage figure is still shown on its own. |
| 2 | The score for topics depends on the day (older practice fades), so a saved snapshot could not otherwise be re-created. | Each snapshot stores the exact inputs and parameters, not just the answer. |
| 3 | Reading the page twice a day would create duplicate snapshots. | One snapshot per student, exam and India-time day, enforced by the database. |
| 4 | A type-checker clash: a response field named `components` hid the module of the same name. | Imported the disclaimer text under its own name. |

## Not finished or not verified

- **Every weight and threshold is my guess** (for example, mock tests count 20 % and speed 5 %). Nothing shows the indicator tracks real exam outcomes, and no teacher has reviewed it.
- **Showing a single readiness number at all is a decision for you.** Even with the disclaimer, students may read it as a promise. The response also carries all eight parts separately, so the app could show only those.
- "Mock" currently means any staff-published test, including repeats of the same one.
- The snapshot is created when the student opens the screen; there is no nightly job, so someone who never looks has no history.
- Not tested on a full-size syllabus or under load.
