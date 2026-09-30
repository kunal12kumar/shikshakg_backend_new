# Phase 2b summary — reading question PDFs

Branch `phase/2b-pdf-extraction` · 2026-09-30 · technical details in [`PHASE_2B_REPORT.md`](PHASE_2B_REPORT.md), query plans in [`phase-2b-explain.md`](phase-2b-explain.md).

## What was done

- **Your PDF book can now be read by the app.** Staff upload it; a background worker finds every question, reads the Hindi, matches each one to the exam it came from, and prepares it for review. Nothing reaches students until a person approves it.
- **It was tested on your real book.** All **291 questions** were found, in order, in about 7 minutes. For the 50 questions we had already checked by hand, 38 came out exactly right and the rest had small spelling slips (about one wrong character per two questions).
- **The app catches the book's own mistakes.** An AI answers each question by itself and flags disagreements with the printed key. It flagged **all six** answer-key problems I found by hand in Phase 2a (Q14, Q29, Q30, Q33, and the doubtful Q6 and Q31). It only flags; it never changes an answer.
- **Review screen data.** Staff see each question next to the page image, with both machine readings, and a list of what needs attention ("no answer", "source unknown", "AI disagrees", "text was corrected"). They can fix anything, then approve.
- **Approved questions go into the question bank** through the same import as before, and wait in its review queue. Re-importing the same book changes nothing.
- **Your three decisions are built:**
  - One exam per recruiting body: "BSSC Exams" is one exam, and each sitting (BSSC Auditor, 07.10.2012) is a paper under it. The book produced 28 papers automatically.
  - Shared PYQ pools: a BPSC student now sees general-studies questions asked in BSSC and Bihar Police exams, each showing where it was really asked. Admins control which exams and subjects are shared.
  - Books don't give the original question number, so those papers are marked "partial": the app never shows "Question 7 of 100" or offers them as a full paper, and the database refuses to call such a paper complete.
- **Question images** (diagrams, image options) can be attached by staff. They're served through short-lived private links, and the practice view never shows explanation images.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **The AI could not read the page images.** Given a page of your book, Nova returned fluent, confident Hindi that was *not on the page* — questions about the Constitution instead of the Mauryas. Not one of 14 matched. | Stopped using AI for reading. The app now uses Tesseract (a real OCR engine with a Hindi model, added to the app's container) and uses the AI only on text it is given, never on images. |
| 2 | **The PDF's own text is corrupted for Hindi** — the font maps letters wrongly, so "इतिहास" comes out as "इततहास". Plain text extraction is unusable. | But its *positions, digits, English letters and brackets are exact*. So the app uses the PDF text only for structure (where each question, option and source line sits) and OCR for the Hindi words. This combination is what makes the result accurate. |
| 3 | **Questions run across columns and pages**, and a question's source line often sits at the top of the *next* column. | A question is followed from its number to the next one, across column and page breaks, and is cropped in pieces. Proven by tests and by the real book (291 of 291 found). |
| 4 | **Three things look like a question number**: the real number, statements numbered "1." inside a question, and rows of a table. Early versions found only 113 of 291 questions. | Numbers only count at the column's left edge (the book's hanging indent), and options are taken as the last complete "(1)…(4)" run before the source. |
| 5 | **The answer-key page hid six questions.** That page is mostly a small-print table, so the app measured "normal text size" from that page and treated its real questions as oversized headings. | Text size is now measured across the whole document. All 291 questions appeared. |
| 6 | **A rotated "Page 11" strip in the margin** was being read as question text. | Rotated text is skipped, and each crop stops just past the real text. |
| 7 | **Source lines come in three shapes**, including one with an unclosed bracket: "(बिहार पुलिस अवर निरीक्षक (दरोगा) परीक्षा, 22.12.2019 (प्रथम पाली)". | The app matches back from the date to the first unmatched bracket, and understands shifts ("प्रथम पाली"). 289 of 291 sources were read. |
| 8 | **Two different recruitments can be held on the same day** (BSSC Amin and BSSC Stenographer, 23.11.2013). Grouping by date alone would merge two papers. | Papers are grouped by exam, date, shift *and* the printed name, with fuzzy name matching so an OCR slip doesn't split one paper in two. |
| 9 | **Letting the AI "fix" the Hindi is risky** — it could quietly rewrite a question or change a number. | A correction is accepted only if it's small and leaves every digit untouched; every corrected field is flagged for the reviewer. This raised fully-correct questions from 32 to 38 out of 50, with no silent rewrites. |
| 10 | **If Bedrock is down, extraction must not fail.** | AI failures are caught, marked "AI unavailable" on the question, and extraction finishes with the OCR text. Covered by a test. |
| 11 | **Shared pools made a student's question list 20× slower** (10 ms instead of 0.5 ms): asking for several exams at once made the database gather every match and sort it. | The query now reads one page's worth from each exam separately (each using its index), merges them, and only then fetches the details: **0.46 ms**, and it stays fast as the bank grows. Found by measuring on 217,000 questions. |
| 12 | **A database rule I added blocked its own migration** (questions must have a number unless their paper is partial) and the auto-generated migration was in the wrong order. | Rewrote the migration by hand: existing questions are filled in first, the old rule is dropped before the new one is added, and upgrade + downgrade were both tested. |
| 13 | **A stray character in one of my edit scripts corrupted a file** (a zero byte inside a Python file). | Caught immediately by the syntax check, found with a byte scan, and rewritten. |
| 14 | **Docker stopped responding** in the middle of the phase (the engine returned errors for every command). | Waited and re-checked rather than guessing; it recovered by itself and the stack was healthy. No project data was touched. |

## Not finished or not verified

- **Only your book has been extracted.** A different publisher's layout may need adjustment. The rules are small, tested pieces, so this is cheap to do — please send another book when you have one.
- **The Hindi still needs a human read.** About one character in fifty is wrong, so approving without reading is not safe yet. The reviewer sees the page image and both machine readings side by side.
- **191 of 291 questions have no exam yet.** The book cites many BPSC recruitments (ASO, LDC, …) that are not the BPSC main exam; guessing would file them under the wrong exam. Add a mapping ("BPSC अनुमंडल पदाधिकारी" → which exam) and press "resolve sources" — no re-reading needed. Tell me which exams these should map to and I'll seed them.
- **The AI's disagreement flag is noisy**: it disputed 107 of 291 answers, and it was right about the six we know of. Treat it as "look here first", not as a verdict.
- **Scanned (photographed) books** are supported in code and tested with a stand-in, but no real scanned book has been run.
- **Diagrams inside PDFs are not cut out yet** — staff can attach images to a question by hand.
- AI cost is logged per run but not yet capped (that belongs with the AI budget work in Phase 6).
- GitHub CI results still can't be seen from here (private repository). Please check the Actions tab for `phase/2b-pdf-extraction`.
