# Phase 6.4 summary — "why was I wrong?" explanations

Branch `phase/6-ai-rag` · 2026-10-01 · plan: [`../PHASE_6_PLAN.md`](../PHASE_6_PLAN.md) · technical details in [`PHASE_6_4_REPORT.md`](PHASE_6_4_REPORT.md).

## What was done

- **A new endpoint:** `GET /api/v1/attempts/{attempt}/questions/{question}/explanation` (optional `?language=hi|en`). After a student submits a test they can ask, for any question in it, why their choice was wrong and why the answer key is right.
- **Safe by construction.** It works only for the student's own attempt, only after it is submitted (during the test it says "not yet"), and only for questions that were in that test. The server, not the AI, decides which question, which key and which option the student chose; the AI is only asked to explain the gap between them. It must repeat the key and the choice back, and if it gets either wrong the answer is thrown away.
- **No remembered facts.** The AI may only talk about what is written in the question, its options and the staff explanation (if there is one). A check rejects any year, century or count that does not appear in the question. When there is no staff explanation it keeps to one or two plain sentences instead of teaching history from memory.
- **One AI call per question and wrong answer, ever.** Explanations are saved and shared between all students making the same choice; the saved copy is retired automatically if the question, its options, its key or its staff explanation is edited. If a burst of students hit the same new case together, only one AI call is made.
- **Never leaves a student empty-handed when it can help it.** If the AI is down or its answer is rejected, the staff explanation from the question bank is returned (marked as such). Only when neither exists does the student get a clear "try again later" error.

- **Daily cap for free students (your decision, 2026-10-01).** Students who have not bought the exam can have a limited number of explanations per day; students who bought it are uncapped. Looking again at a question already explained that day costs nothing, and an explanation that could not be delivered is not charged. Over the cap gives a clear 429 with the limit and the reset time (midnight India time). `GET /api/v1/ai/quota?exam_slug=…&kind=explanations` shows the remaining count. **The number is a placeholder: 5 a day** (`free_explanations_daily` in the AI policy, changeable without a deploy).

## What I measured

On 10 real Hindi PYQs, with the AI choosing a wrong option:

| Model | Usable explanations | Notes |
|---|---|---|
| Nova Lite, first prompt | 6 of 6 well-formed, **3 of 6 stated wrong facts from memory** (e.g. "Bimbisara was Ashoka's grandfather", "Bodh Gaya is the Buddha's birthplace") | rejected |
| Nova Lite, stricter prompt | 1 of 10 | mostly skipped the "why the key is right" part |
| **Nova Pro, stricter prompt** | **10 of 10** | short, kept to the question's own facts; two mild outside facts (that Fa-Hien came before Harsha; that Chandragupta was a Gupta ruler), both true |

So explanations use Nova Pro. At about 500 tokens in and 80 out it costs roughly a tenth of a cent, once per question and wrong choice.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **The cheap model invented false history** when asked to explain. | A stricter prompt (v2) forbidding anything not in the question, a number guard, and a switch to Nova Pro after measuring both. |
| 2 | **Stricter rules made Lite stop explaining at all.** | Same measurement; chose the model that follows the rules. |
| 3 | **An English request got a Hindi test answer** from my fake model, and the language check correctly rejected it. | Made the test double language-aware; the check now has a test of its own. |
| 4 | **Devanagari digits and linter rules** (ambiguous-character warnings) fought over the number guard. | Built the digit patterns from character codes instead of literals. |
| 5 | **Plain (non-async) tests inside the database test folder crash on Windows**, as in earlier phases. | Moved the pure parsing and validation tests to the unit folder. |
| 6 | **Two students asking at once would both pay for the AI.** | A short Redis lock lets one generate while the others wait for the saved row; fails open if Redis is down. |
| 7 | **The test suite was running while I wanted to add a database migration**, which could have confused its migration test. | Waited for the 6.3 run to finish before touching models or migrations. |

## Not finished or not verified

- **Quality is judged on a handful of cases by me, not a subject expert.** The 10 cases were chosen from the 50 imported PYQs. The Pro explanations are short and mostly restate the question; they are safe rather than rich.
- **The reference explanation barely exists yet.** The imported PYQs have none, so most explanations are the brief, no-extra-facts kind. Richer explanations need staff explanations (or verified grounding) stored with the questions.
- **The number guard catches invented numbers only**, not invented names or events. Those rely on the prompt and on Pro following it.
- **The free cap of 5 a day is a placeholder** and counts explanations delivered, whether freshly written or from the shared cache (so the cap limits free-tier usage, not just AI spend). Entitled students have only the 30-a-minute rate limit.
- **Multi-correct questions** work in principle (several letters are compared as a set) but have no live test.
- **No live HTTP run through the Docker stack** and no load test.
