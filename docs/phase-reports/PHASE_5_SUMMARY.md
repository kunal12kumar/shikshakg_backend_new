# Phase 5 summary — video courses

Branch `phase/5-courses` · 2026-09-30 · technical details in [`PHASE_5_REPORT.md`](PHASE_5_REPORT.md).

## What was done

- **Courses now exist.** A course belongs to one exam and is organised as Course, Section (usually a subject), Chapter, Lecture. Staff build them, upload a video per lecture, attach notes (PDF, slides, plain text) or links, and tag each lecture with the syllabus topics it teaches.
- **Anyone can browse; only buyers can watch.** The public course page shows titles, lengths and which lectures are free previews, but never a video link. Watching needs the course purchase, or the lecture must be a free preview. Buying a test series does not unlock courses, and a course bought for one exam does not unlock another exam's.
- **Video links are short-lived.** The app hands out a signed link that stops working after an hour; notes and PDFs get a five-minute link. A forged or expired link simply doesn't work.
- **Progress is remembered.** The player reports its position every few seconds; reopening a lecture resumes where you stopped. A lecture counts as finished once about 90% of it has been watched (or the learner marks it done), and the course shows an overall percentage. Progress can never go backwards, even with several tabs or a flaky connection.
- **Bookmarks and notes.** Learners can bookmark lectures and questions and write timestamped notes on a lecture. Notes are private, even from staff.
- **Learn, then practise.** Each lecture links to its topics, how many previous-year questions exist for each, the practice endpoint, and the exam's tests.
- **Staff can reorder freely.** Sections, chapters and lectures are reordered by sending the new order. A lecture can only go live once it has a video, and a course only once it has a live lecture.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **Reordering items in a list clashes with itself**: moving lecture 2 to position 1 briefly gives two lectures position 1, which a normal uniqueness rule rejects. | The "position must be unique" rule is checked at the end of the transaction instead of after each row, so a whole reorder is applied as one step (and a partial or duplicated order is refused up front). |
| 2 | **Two tabs (or a retry) sending progress out of order** could move a learner's position or watched time backwards. | One database statement decides: an older update is ignored, watched time only ever grows, and "completed" stays completed. Twenty simultaneous updates are tested. |
| 3 | **Course progress as a counter would drift** if two lectures finished at the same moment. | The percentage is recalculated from the stored lecture rows each time a lecture completes, so it is always exactly right. Tested with concurrent completions. |
| 4 | **The local database was one migration behind after my last phase's rollback test**, so the first upgrade for this phase failed. | Re-applied the earlier migrations, then this one, and verified apply, undo and re-apply. |
| 5 | **A missing import in the new migration** stopped it (the shared "last updated" trigger helper). | Added it, and confirmed with the project's own check that every table with a last-updated column has its trigger. |
| 6 | **Type-check noise**: a shortcut for the reorder rule confused the type checker. | Wrote the rule out explicitly. |

## Not finished or not verified

- **No real cloud video delivery.** Videos are stored and served from the app's local storage with signed links. The CloudFront/S3 setup, presigned uploads for large files and HLS streaming all wait for the AWS environment. Uploads are currently limited to 200 MB each.
- **No speed test** of the progress-saving path, so no claim about how many learners can watch at once.
- **No piracy protection beyond short-lived links.** Someone with a valid link can share it until it expires, and screen recording can't be stopped (accepted in the plan).
- **The app trusts the uploader's video length** and doesn't inspect the file.
- **Access is per exam, not per course**: a purchase opens every course of that exam.
- **Not run against a rebuilt Docker image or staging**; verified with the full automated suite (489 passing) against the local database.
- **The AI usage limits from Phase 3 are still not built.**
