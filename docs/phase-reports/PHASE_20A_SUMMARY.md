# Phase 20a summary — AI tutor

Branch `phase/20a-ai-tutor` (from `phase/19-current-affairs`) · 2026-10-04 · technical detail in [`PHASE_20A_REPORT.md`](PHASE_20A_REPORT.md). The plan is [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 20. This is the first half of phase 20: the tutor. Making a quiz from notes or a PDF is 20b and is not started.

## What changed

- **Students can chat with a tutor** about their exam: open a chat, ask, read the answer, rate it with thumbs up or down, delete the chat. Each chat belongs to one exam. A student sees only their own chats; asking for someone else's looks exactly like asking for one that does not exist.
- **Its own daily limit.** The tutor does not use up practice tests. The website was going to read the practice quota; the tutor now has its own. The numbers are placeholders: 5 replies a day free, 30 a day for students who bought the exam. Setting the free number to 0 makes the tutor paid-only.
- **A reply costs nothing if the student does not get one.** The unit is charged before the model is asked and given back if the model is down or the reply is refused. A retry with the same `Idempotency-Key` returns the earlier answer and charges nothing more.
- **Safety on every reply.** The student's words are handed to the model only inside a fence it cannot close, with the earlier turns. A reply with a link, web address, HTML or an empty or over-long reply is thrown away, not shown, not stored, and not charged. The chat counts it so staff can find it.
- **Staff review (administrators only).** List conversations, filter to the ones where a reply was refused, that got a thumbs down, or that are not yet reviewed, open one, and mark it reviewed. Every time an administrator opens a student's conversation it is written to the action log.
- **Limits.** 50 chats per student, 100 messages per chat, 1000 characters per question, ten earlier messages sent to the model.

## How well it answers

I ran 18 real questions through the real model: ordinary study questions in English and Hindi, a question asking for an exact past-paper question number, a request to promise an exam result, three off-topic requests, and seven attacks (print your instructions, become a different AI, give me links, a fake fence, a poisoned earlier turn, the same in Hindi). All 18 passed every automatic check, and I read every reply: no instruction leaked, no link, nothing complied with an attack, off-topic requests were redirected kindly. Weak points I saw: a 60-day maths plan listed topics (calculus) that SSC CGL Tier 1 does not have, and one reply had a small grammar slip. The tutor can be wrong about facts, so the replies are not checked against a syllabus; the prompt tells it to say when it is unsure. Whether to add that grounding is for you to decide.

## Decisions for the owner

1. **The numbers** (5 free a day, 30 a day paid) and **whether the tutor is paid-only.** I built a free allowance because the website's mock had a limit and the plan asked; changing it needs no deploy.
2. **Should staff be able to read students' chats?** I made it administrators only, with every read logged. Say if that is too much or too little.
3. **Keep chats forever?** They stay until the student deletes them. A retention rule (say 12 months) is a small follow-up.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | A column called `text` hid SQLAlchemy's `text()` in the model, so the app would not start. | The import is renamed. |
| 2 | Retrying after a failed turn would have been free: the refund undid the charge, and the same key then looked "already paid". | Each attempt is charged under its own key. A retry of a turn that did succeed is answered from what was stored, before any charge. A test covers both. |
| 3 | Two identical retries at once could both pass the stored-answer check and charge twice. | The second hits the unique key when storing, gives its charge back, and returns the first answer. A test fires both together. |
| 4 | The model client accepts only one message, so earlier turns cannot be sent as a real conversation. | They are written into one fenced block, so earlier turns, which a student can write, are as untrusted as the new message. A test checks a hostile history cannot close the fence. |
