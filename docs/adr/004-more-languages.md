# ADR 004 — More languages

Status: **proposed** · 2026-10-02 · sketch: `languages`, `language_quality_checks`, `exam_languages`

## Context
V1 is Hindi and English (plan Q8). The two codes are hard-wired as CHECK constraints in several places I found by search: `users.preferred_language`, `courses.language`, `pdf_extraction` and the question translations enum; tests and attempts carry a language too. Adding a language therefore touches schema, enums, OCR, embeddings, AI generation and the review tooling at once, and a language that is "supported" but weak does harm quietly (poor recall in practice questions, wrong explanations).

## Decision (proposed)
1. **A `languages` reference table** (ISO 639-1 code, English and native names, `enabled`) replaces the scattered CHECK lists with foreign keys. One migration changes every site; Hindi and English are the first rows. Until then, adding a language is a code change in each place.
2. **A language is enabled only with evidence**, stored in `language_quality_checks`: (a) embedding recall measured on a bilingual sample as Phase 6 did for Hindi and English, (b) an OCR sample for PDF extraction (needs the Tesseract language pack; not installed here), (c) a reviewed sample of AI explanations and questions by a fluent reviewer. Each check has a threshold fixed before measuring. Failing any keeps the language off.
3. **`exam_languages`** says which exams are offered in which language, so an exam need not be translated entirely at once.
4. **Fallback chain** is requested language → English; the response says which language it returned. Missing translations are visible to staff as a coverage report.
5. **Translations are reviewed, not machine-published.** Machine drafts may enter the existing review queue; none auto-publishes.

## Consequences
- The refactor in (1) is the bulk of the work and is mostly mechanical, but it touches the core question tables, so it needs a careful migration and the full test suite.
- Content in a new language is the larger cost: questions, explanations and lectures.
- Model support for a language (Titan embeddings, Nova generation) must be **checked against current documentation before committing**; I did not verify it.

## Rejected
- Adding a language by widening the CHECK lists (repeats the problem each time).
- Enabling by configuration flag without measured quality.
- Auto-translating the whole bank.

## Open questions for the owner
1. Which language first (for example Marathi, Bengali, Tamil), and for which exam? Without demand data this is a guess.
2. Who reviews content in it?

## Tests that would be required
Migration round trip and every former CHECK still enforced by the foreign key; fallback behaviour; an exam not offered in a language never returns it; recall check reproducible from stored measurements.
