# ADR 001 — Current affairs

Status: **proposed** · 2026-10-02 · sketch: `current_affairs_items`, `current_affairs_item_exams`, `current_affairs_translations`

## Context
Many Indian government exams ask recent-events questions. Plan §7 reserves `current_affairs_items` with exam / subject / topic / date / importance / language tags, deliberately **not coupled to PYQs** (a PYQ is a fixed past question; a current-affairs item is perishable).

## Decision (proposed)
- An item = a dated fact with `importance` 1-3, optional subject and topic, a named source and an https `source_url`, and translations per language (`headline`, `summary`), mirroring `questions` / `question_translations`.
- **Exam tagging through a link table** (`current_affairs_item_exams`), because one event matters to several exams; every student read goes through `exam_id`, preserving exam isolation.
- **Staff-written, reviewed, then published.** Status draft → published → retired, audited, with a second reviewer, the same shape as the question review queue. Summaries are our own words (copying a news article is a copyright problem; I have not taken legal advice).
- An optional AI helper may draft a summary from a **staff-pasted source text only**, validated and reviewed like AI questions; it never fetches news itself and never publishes.
- Student API: `GET /current-affairs?exam_slug=&from=&topic_id=&importance=` keyset-paginated newest first, language by preference with fallback to English.
- Later, not now: questions tagged to an item (a quiz from this week's items), a recommendation reason code, a push category (ADR 003).

## Consequences
- Needs steady editorial work; without it the feed goes stale and trust drops. This is the real cost, not the code.
- Not added to the RAG store: freshness and exam scoping are hard to guarantee there, and a wrong "fact" would be generated with confidence.

## Rejected
- Scraping or syndicating news automatically (accuracy, copyright, no review).
- An open feed not tied to exams (breaks exam isolation and relevance).
- Treating items as questions (different lifecycle).

## Open questions for the owner
1. Who writes and who reviews, and at what daily volume? If nobody, do not build this.
2. Is a monthly digest enough instead of a daily feed?
3. Free or paid?

## Tests that would be required
Exam isolation across the link table; language fallback; draft/retired never visible; keyset pagination stability; https-only source constraint; query-count test (no N+1 on translations).
