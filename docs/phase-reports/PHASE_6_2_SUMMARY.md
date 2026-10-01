# Phase 6.2 summary — the question generation engine

Branch `phase/6-ai-rag` · 2026-10-01 · plan: [`../PHASE_6_PLAN.md`](../PHASE_6_PLAN.md) · technical details in [`PHASE_6_2_REPORT.md`](PHASE_6_2_REPORT.md).

This slice makes the system write new exam questions from a real question plus Wikipedia text, checks them, and stores the survivors **in review** (never live) with a full trail. It is not exposed to students yet (that is 6.3).

## What was done

- **One source question in, at most one new question out.** Each AI call sees exactly one real question and one block of Wikipedia text for its own topic. The writer holds no database access and cannot pick its own sources or mix topics. Tests enforce this.
- **No facts invented.** If Wikipedia gives nothing usable for a topic, that question is skipped with the reason recorded. The writer must also quote one sentence copied word for word from the Wikipedia text; if the sentence is not really there, the draft is rejected.
- **"Different fact, not a reword" is checked three ways.** Word overlap with the source, a similarity score using the question embeddings (against the source and against every question already in the bank, including real PYQs), and a reviewer model that is shown the source and the nearest existing questions and asked whether the new one tests the same fact.
- **Other checks.** Four distinct options, right language and script, a scope check (is it really about this topic?), and an independent "solver" that answers the question without seeing the key; disagreement rejects it. A reviewer also checks that the Wikipedia text actually supports the key and that only one option is correct.
- **One repair, then stop.** A rejected draft gets one second try with the exact problem fed back. After that it is recorded as failed. Per-run token and cost caps stop spending.
- **Everything is recorded.** Every source question gets one row saying how it ended and why, with each check's result, token use and estimated cost. Accepted questions are created as AI questions **in review**, tagged with their run, and indexed so later duplicate checks see them. Automatic publishing exists but is **off**.
- **A staff command** to publish AI policy versions (`publish-ai-policy`) and a curated Wikipedia page per topic. The BSSC history policy (v3) is published in the dev database.
- **An evaluation script** (`scripts/eval_generation.py`) with five configurations (A generator only … E the full pipeline).

## Results (15 real sources, one per topic; I judged outputs by reading them, I am not a subject expert)

| Configuration | Good new questions among outputs |
|---|---|
| A: model alone, no Wikipedia | 4 of 14 |
| B: + Wikipedia text | 6 of 13 |
| E: + all checks and one repair | 9 of 12 accepted (3 weak ones got through) |

- In E, all 3 rejections were genuinely bad drafts (one a reword of its source, two ambiguous).
- Cost: about $0.045 for the 15 sources, roughly half a cent per good question.
- Without checks, common faults were rewording the source, two correct options, and wrong keys. The grounding text and the checks each removed a share of these.
- The persisted run wrote the run, item and check rows, and created and indexed the accepted question.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **Searching Wikipedia by topic name often found the wrong page** (for "Ancient Places and Names" it found a list of US towns), and the model then wrote an off-topic question that passed every other check. | Staff-curated page per topic in the policy, a search fallback that adds "India", a guard that rejects searched pages not mentioning India enough, and an LLM scope check. Vague topics stay unmapped on purpose and are skipped. |
| 2 | **The relevance guard wrongly rejected a curated page** (Maurya Empire). | The guard now applies only to searched pages; curated pages are trusted. |
| 3 | **A reworded copy of the source question passed all the other checks.** | Added the lexical and embedding checks, then a reviewer model; in testing the combination caught it. |
| 4 | **Embedding similarity alone can't separate rewords from different questions** (reworded pairs scored 0.735–0.97; different same-topic questions up to 0.766). | Set the cut-off at 0.80, which wrongly rejected none of 86 different pairs but misses the two weakest reworded pairs; the reviewer model covers the middle. Marked provisional. |
| 5 | **Word overlap at 0.35 rejected a valid short question** (23rd Tirthankara). | Raised to 0.6 (near-verbatim copies only). |
| 6 | **Nova Lite as the reviewer called almost everything "the same fact"**, even after being made to state both facts first. | Added a separate critic model setting, defaulting to Nova Pro. Pro was better but not perfect. |
| 7 | **A draft repeated a different real question's fact** (Ashoka's capital) and slipped through, since the reviewer compared only with the source. | The reviewer now also sees the three nearest existing questions. |
| 8 | **Dev database has duplicate imports** that made the duplicate check compare against copies of the source itself. | The evaluation confines the duplicate neighbourhood to the golden-set questions. Production does not use this option. |
| 9 | **Shell quoting kept breaking multi-line edits** and ruff rewrote some Unicode escapes into raw characters, triggering lint. | Moved edits into script files and added targeted lint exemptions. |
| 10 | **A permission-check outage** blocked commands for a while. | Retried; no work was lost. |
| 11 | **Tests reused identical fake drafts across runs**, which the duplicate check correctly rejected. | Gave the second run a different draft. |

## Not finished or not verified

- **Small, hand-labelled sample.** 15 sources, labels by me. The ladder numbers show direction, not precision. Steps C and D were run but not hand-labelled.
- **The grounded reviewer is imperfect.** It sometimes flags a fine question and can miss one whose cited evidence contradicts its key (a "Kalinga is/is not a Mahajanapada" case got through earlier). Three weak questions got through in E. Everything lands in review for a human.
- **Thresholds are provisional** (10 reworded pairs, 86 different pairs).
- **Hindi quality is unreviewed by an expert.** Some outputs have awkward wording or odd distractors.
- **Wikipedia text is English; questions are Hindi.** Facts come from one page per topic and may be thin or contested.
- **Placeholder contact in the Wikipedia User-Agent** must be replaced with a real address before production use.
- **Sequential only.** One LLM call at a time per run; parallel generation would need a duplicate re-check at commit time.
- No student-facing endpoint, quota use or job queue yet (6.3). No explanation generation (6.4). Difficulty is inherited from the source, not judged.
