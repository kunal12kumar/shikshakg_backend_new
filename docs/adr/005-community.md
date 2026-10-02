# ADR 005 — Community (discussion)

Status: **proposed: do not build yet** · 2026-10-02 · sketch: `community_posts`, `community_reports` (only if approved)

## Context
Discussion under questions ("why is B correct?") is common in exam-prep products and could reduce support load. It is also the one extension whose cost is people and legal exposure, not code: abuse, spam, cheating links, copyright, harassment (many students are young), misinformation about exam dates, and a public record of user-generated content that must be moderated and, on request, deleted.

## Decision (proposed)
**Not in the near term.** If the owner wants it, build the narrowest useful form:
- Discussion **only on a question** (never free-form feeds), exam-scoped, in the student's exam.
- **Pre-moderation for new accounts** (`pending` until a moderator approves; trusted after a clean history), report button, hide/remove by staff, audited.
- Short text only (2,000 characters), **no images, links, direct messages or follows**; a visible pseudonymous name, not the real name or email.
- Rate limits per student, a profanity/spam pre-filter, and the explanation from staff always shown above student posts.
- Possibly limited to paying students to reduce abuse (a product choice).
- A takedown, retention and deletion path from day one (DPDP erasure must anonymise posts rather than orphan them: the sketch uses `ON DELETE RESTRICT` on the author on purpose, so deletion must be a deliberate anonymisation step).

## Consequences
- Needs a named moderator, response times and a grievance process. **Indian rules on intermediaries and user content apply and need legal advice before launch; I have not assessed them.**
- Moderation volume is unknowable without users; plan for it to be a standing cost.

## Rejected
- Open forums, chat, direct messages (unmoderatable at our size).
- AI-only moderation (not accountable).

## Open questions for the owner
1. Is community wanted at all, and who moderates, with what service level?
2. Who is the grievance contact, and has a lawyer reviewed the content policy?

## Tests that would be required (if built)
Exam isolation; pending posts invisible; report/hide flow and audit; rate limits; erasure anonymises authored posts; no personal data in the displayed name.
