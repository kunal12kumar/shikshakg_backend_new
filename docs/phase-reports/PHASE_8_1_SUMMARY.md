# Phase 8.1 summary — recommending lectures, courses and tests, without giving away paid content

Branch `phase/8-recommendations` · 2026-10-01 · technical details in [`PHASE_8_1_REPORT.md`](PHASE_8_1_REPORT.md).

## What was done

The "what next?" list now covers learning content as well as practice:

- **Learn a weak topic:** if a student is weak in a topic and a lecture on it exists, it is suggested.
- **Continue your course:** pick up the unfinished course where they left off, at the next lecture.
- **Practise what you just learned:** after finishing a lecture, suggest practice on its topic while it is fresh. This ranks above "continue".
- **Take your next test:** the first test in the test series they have not taken yet.
- **Start here:** for a brand-new student, a free test to begin with (or a free lecture).
- **"Strengthen <topic>" now practises that topic** (before, it started a general mixed test).

## The rule about paid content

Each content item is either **open** (free preview, staff, or the student has bought the right access) or **locked**. A locked item shows **only a "buy this" prompt** for the cheapest product that unlocks it, with its price. It never contains a link, an id, or even a hidden reference to the lecture or test behind it. If something is locked and nothing is on sale that unlocks it, it is simply left out, so students never hit a dead end. If a student's access lapses, "continue your course" turns into a purchase prompt. The "buy" prompts can be switched off with one setting.

## Checked for slowness

The number of database requests does not grow as the content grows: one test builds a catalogue with six topics, six courses and more tests, and the list gets longer (2 items to 5) while the request count stays at 14.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **A real leak, caught by my own test:** the internal "key" of a locked item still contained the id of the paid test, and keys are sent to the app and logged. | Locked keys now read "locked"; a unit test checks that no locked item contains its content id anywhere, and an integration test checks the whole response. |
| 2 | One query per topic would have slowed the list as content grows. | Used one query for all topics at once, and wrote the request-counting test. |
| 3 | The 8.0 tests assumed practice-only advice; the new content items changed the lists. | Updated them to describe the new, correct behaviour (for example, taking the test retires "start here" and "next test"). |
| 4 | Ordering the "recently finished lectures" by recency and picking one topic per lecture in one query. | Used a ranked sub-query (window function) instead of a "distinct" that forced the wrong order. |

## Not finished or not verified

- **Rules and scores are my guesses.** Nothing shows this ordering helps students.
- **"Cheapest product" and "show buy prompts to free students" are defaults I chose**, not your decisions. Please confirm or change them.
- **Locked items still show the lecture or test title in the sentence** (titles are public in the course outline); only ids and links are hidden.
- **Access is for the whole exam today**, so "locked" means "no access of that kind for this exam".
- The lecture suggested for a topic is the first in course order, not the best match for the student.
- Caching, refresh-on-change events and "that helped / dismiss" feedback come in 8.2.
