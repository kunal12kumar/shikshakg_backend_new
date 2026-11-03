# Phase 6.3 summary — AI practice tests for students

Branch `phase/6-ai-rag` · 2026-10-01 · plan: [`../PHASE_6_PLAN.md`](../PHASE_6_PLAN.md) · technical details in [`PHASE_6_3_REPORT.md`](PHASE_6_3_REPORT.md).

## What was done

- **Students can ask for an AI practice test.** `POST /api/v1/ai/practice-tests` with an exam, a topic, a count and a language. The server answers immediately (202) with a job; the test is built in the background. `GET /api/v1/ai/practice-tests/{job}` shows progress, and once the test is ready the student attempts it through the normal test endpoints. `GET /api/v1/ai/quota?exam_slug=…` shows how much quota is left and when it resets.
- **Quota is charged exactly once.** Checking access, charging the quota and creating the job happen in one database step. A retry with the same `Idempotency-Key` returns the same job without charging again; eight simultaneous requests against a limit of three produced exactly three jobs. Out of quota gives a clear 429 with the limit and the reset time.
- **Who gets what quota.** Students who bought the exam's test series draw on a daily allowance for that exam; everyone else uses the small free monthly quota. Both are still the **placeholder numbers** (10 a day, 3 a month; one request = one test).
- **Only vetted questions are served.** The test is made from published AI questions for the topic that the student has not seen in the last 30 days. If there are not enough, it is topped up with real previous-year questions the student is allowed to study (full bank if they bought the exam, free-preview papers otherwise). **Nothing waiting in review or draft is ever served.**
- **Short tests are still delivered.** If only some questions exist the student gets a shorter test and the shortfall is recorded. If nothing at all exists, the job fails and the quota is given back.
- **Failures never cost the student.** A crash or a failed job marks the test failed and refunds the quota once. A job claimed by a worker that dies is picked up again by a one-minute sweep; two workers can never build the same test twice.
- **Optional background top-up of the bank.** When a request found too few questions, the system can queue a generation run into the review queue so the next student finds more. It is **off by default** (policy switch), limited to once per topic per six hours, and its output still needs human review before any student can see it.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **The earlier plan said to generate missing questions during the request, but generated questions now wait in review**, so they could never reach the student in the same request. | Serve only already-published questions (AI first, then real PYQs); generation became an optional background top-up for later students. |
| 2 | **Paid-only questions must not leak through the AI path.** | The PYQ top-up reuses the same access rule as PYQ practice (full bank only with the entitlement; free-preview papers otherwise). |
| 3 | **A retry could double-charge or create two jobs**, including two retries at the same instant. | Idempotency key stored on the job with a unique index; the charge uses its own idempotent ledger key; the loser of a race reads back the winner's job. |
| 4 | **A job that crashes after charging could leave the student paying for nothing.** | One shared failure path marks the test failed and refunds, keyed to the request so a refund can happen only once. |
| 5 | **Lost wake-up messages or dead workers would leave jobs hanging.** | A conditional claim (pending → running) plus a lease, and a sweep every minute that re-dispatches stale jobs. |
| 6 | **The worker runtime object gained a new field** that older tests built without. | Made it optional with a default; added the field the bank-fill task needs. |
| 7 | **Shell and tool hiccups again** (quoting; a transient permission-check outage in the previous slice). | Used script files for multi-line edits; retried. |

## Not finished or not verified

- **No real browser or HTTP load test of the live stack.** The API and worker are tested in-process against real PostgreSQL and Redis, not through Docker, and with no load test.
- **Quota numbers are still placeholders** and the unit (one request, any size up to 30 questions) may need to change to questions-based.
- **The shortfall mostly gets filled with real PYQs** until staff review and publish AI questions. Nothing is auto-published.
- **Only topic practice (`AI_TOPIC`).** Full-exam mode, adaptive mode and difficulty selection are not built. Language must have a translation for every picked question (or be bilingual).
- **"Recently seen" is any question that appeared in the student's own earlier tests**, not only ones they answered.
- **Bank-fill's real-model path** reuses the 6.2 pipeline and was verified with a stand-in; it has not been run live from this trigger.
- Students are not told if their requested count could not be met until they look at the finished job.
