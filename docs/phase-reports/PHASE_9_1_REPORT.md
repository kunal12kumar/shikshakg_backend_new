# Phase 9.1 report — topic prerequisite graph

Branch `phase/9-advanced-intelligence` · 2026-10-02 · migration `d0d9d4bf795f` · plan: [`docs/PHASE_9_PLAN.md`](../PHASE_9_PLAN.md), plan §16 (Phase 9: "topic prerequisite graph").

## What was built

- **Table `topic_prerequisites`** (PK `(topic_id, prerequisite_topic_id)`, both FKs to `topics` with `ON DELETE CASCADE`, `created_by`, `created_at`; check `topic_id <> prerequisite_topic_id`; index on the prerequisite for the reverse lookup). An edge `(a, b)` means "learn `a` before `b`". The graph is catalogue-wide, not per exam; an exam's view is the subgraph over its syllabus topics.
- **`catalog/graph.py` (pure):** `find_cycle` and `would_create_cycle` (iterative, deterministic, a 5,000-node chain is fine, returns the cycle as a closed path), `topological_order` (prerequisites first; among ready topics the smallest first, stable; *changed in 9.2 from a FIFO queue, which could push a topic behind every unrelated ready one*, ignores edges leaving the node set, raises `CycleError` with the path), `prerequisite_depths` (shortest distance of every direct and indirect prerequisite), and `foundation_gaps` (the prerequisites of a topic that are weak, under 60 %, or never practised, deepest foundation first then weakest). The last one is what 9.2 and 9.3 will use.
- **Staff edit:** `PUT /api/v1/admin/topics/{topic_id}/prerequisites` `{prerequisite_ids: [...]}` replaces the topic's whole list (an empty list clears it; duplicates are dropped; at most 10). Staff only (a student gets 403). Refusals, each leaving the graph untouched: 400 `self_prerequisite`, 400 `unknown_topic` (listing the ids), 404 `topic_not_found`, 422 for more than 10, and **409 `prerequisite_cycle` with the cycle as ids**. Every edit is written to the admin audit log with the before and after id lists.
- **Concurrency:** every edit runs under one transaction-scoped advisory lock. A cycle cannot be a database constraint, and two staff members could each make an acyclic edit that together closes a circle (a -> b and b -> a); the lock serialises them so the second sees the first. Tested with two simultaneous edits: exactly one succeeds, one gets 409, and one edge remains.
- **Reads (signed-in users):** `GET /api/v1/topics/{topic_id}/prerequisites` (direct prerequisites, what the topic unlocks, and **all** prerequisites in learning order, foundations first) and `GET /api/v1/exams/{exam_slug}/topic-graph` (the exam's syllabus topics in learning order with the edges whose two ends are both in the syllabus). Topic ids are used throughout because topic slugs are only unique within a subject.

## Tests (23 new)

Unit (`test_topic_graph.py`, 15 with parametrisation): chain and diamond are acyclic; 2-cycles, 3-cycles, self-loops and a cycle not at the start are found and reported as a closed path whose every step is a real edge; a 5,000-node chain does not overflow; `would_create_cycle` on redundant versus closing edges; topological order is prerequisites-first, stable and alphabetical on ties; edges outside the node set are ignored; a cycle makes ordering fail with its path; 50 random acyclic graphs of 30 nodes order correctly; depths are shortest distances; foundation gaps are deepest first, the 60 % line is not weak, unknown means unpractised, no prerequisites means no gaps. Integration (`test_topic_prerequisites.py`, 8): the access matrix (401 and 403); a chain reads back in learning order with `unlocks`; replace is a full replace, deduplicates and clears; each bad edit is refused with its code and changes nothing; a circle is refused with the cycle ids and the graph is untouched; the concurrent-edit race; the audit rows carry before and after; the exam graph is in learning order and excludes edges that leave the syllabus. Gates: ruff, format, mypy (187 app files), import-linter (4 kept), `alembic check`, migration round trip.

## Not verified / remaining risks

- **No topic prerequisites exist yet.** The graph is empty until staff fill it in; nothing in the seed data has any, and the content of those relationships is a curriculum decision I cannot make. Until then 9.2 and 9.3 behave exactly as before.
- Edges are unweighted ("required first"); "helpful" or "strongly recommended" levels, and per-exam overrides, are not modelled.
- An edge that leaves an exam's syllabus is invisible in that exam's graph, though it still counts for the topic's own `learning_order`.
- A prerequisite list for a topic is replaced as a whole, so two staff members editing the same topic last-write-win (the lock only prevents cycles, not lost updates).
- Topic ids only; there is no slug or name lookup endpoint.
- No bulk import and no admin screen data (the list of all edges); a `GET` of the full graph for editing is not provided.
- Not load-tested; edges are read in full for each edit (fine for hundreds of topics, untested beyond that).

Full suite: 962 passed, 1 skipped (tesseract not installed). Run in two halves (757 + 205).
