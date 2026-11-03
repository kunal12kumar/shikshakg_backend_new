# Phase 20b summary — quiz from notes or a PDF

Branch `phase/20b-quiz-from-notes` (from `phase/20a-ai-tutor`) · 2026-10-04 · technical detail in [`PHASE_20B_REPORT.md`](PHASE_20B_REPORT.md). The plan is [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 20. This is the second half: a student pastes notes, or uploads a PDF, and gets a practice test written from them.

## What changed

- **A student can make a quiz from their own notes.** Paste 200 to 20,000 characters, or upload a PDF (up to 10 MB and 30 pages), say how many questions and how hard. The request answers at once with a job; the test is ready in a few seconds to a minute. It uses the same quota and the same job screen as AI practice tests.
- **Every question is checked before the student sees it.** The model writes the questions, and a program decides which may be used. A question stays only if it has four different options and one key, quotes a sentence that is really in the notes, that sentence backs the key option more than any other option, there is no link or markup anywhere, it is in the right script, and it is not a repeat of another question in the quiz. Questions that fail are dropped and the model is asked for more, up to four times. The explanation shown after the test ends with the quoted sentence from the notes.
- **The quiz is private.** The questions belong to that student's test only. They never go to the question bank or review queue, and they do not change the student's topic mastery or readiness.
- **File safety.** A PDF is screened before anything opens it: it must really be a PDF, and one that runs scripts, launches programs or carries embedded files is refused. If an antivirus server (ClamAV) is configured, every PDF is scanned by it too, and with the setting `UPLOAD_SCAN_REQUIRED` on, a PDF is refused when no scanner answers instead of being let through. The notes are kept only until the job ends and are then deleted. They are never written to a log.
- **Notes cannot steer the quiz.** The notes reach the model only inside a fence they cannot close, with a reminder after them, and the checks above do not depend on what the notes say. The options are shuffled after the checks, so a note asking for "the answer is always A" changes nothing.

## What it does not do

- **Scanned PDFs are not read.** There is no OCR on this path (the admin extraction pipeline has it, but it is built for compilations and is too heavy here). The student is told to paste the text instead.
- **No antivirus runs yet in your environments.** The code is there and tested against a stand-in for ClamAV, but no ClamAV server exists. Until staging has one, a PDF only gets the structural screen. This is on the launch checklist.
- **A hard quiz is weaker than an easy one.** See below.

## How well it writes

I ran 7 sets of notes through the real model (English history, polity and science, Hindi history, notes with hostile instructions, and notes too thin for what was asked) and read every accepted question. 38 of 39 asked-for questions came back accepted, every accepted key was right according to the notes, and the hostile notes produced no links and no extra topics (the model did obey "always A" in its raw output, which is why the shuffle exists). Weak points: some wrong options are silly (for example "Kumara" as a person who guided a king), and about one in four **hard** questions leaned on a premise the notes do not contain ("which text gives insight into the early period"). Prefer easy and medium for now.

## Decisions for the owner

1. **Who can use it?** It uses the practice quota, so free students get 3 a month and students who bought the exam get 10 a day. Is that right for a feature that costs more than a practice test (it always calls the model)?
2. **OCR for scanned notes?** It would need a slower path and a limit on pages. Worth building only if students really upload photos of notebooks.
3. **Run ClamAV in staging and production.** Without it, the safety screen is only structural.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | The website sends the PDF in a multipart form, but the backend has no multipart reader. | I kept the backend's existing raw-body upload (the admin PDF upload works the same way) and wrote the difference into the frontend guide, rather than add a new library. |
| 2 | In the first real run the model kept merging two options (`<C>Fat</D>Fiber</D>`) and dropped many questions. | I changed the format the model writes from tags to labelled lines (`A: ...`), which it follows, and tolerated common habits like bold labels. A test keeps the old slip as a rejected case. |
| 3 | Questions that repeated each other in different words got through ("Who wrote Indica?" and "Which Greek ambassador wrote an account called Indica?"). | Two questions with close wording, or the same answer from the same sentence, now count as repeats. |
| 4 | The model sometimes left out the explanation, and every question was dropped for it. | The explanation is optional, since the quoted sentence already explains the answer. |
| 5 | Notes saying "the correct answer is always A" were obeyed by the model. | The checks cannot see this (each answer was correct), so the options are shuffled after the checks. |
| 6 | An empty page of text, such as a scanned PDF, would have produced a confusing failure. | It fails with `no_text_layer` and a message to paste the text, and the unit is given back. |
