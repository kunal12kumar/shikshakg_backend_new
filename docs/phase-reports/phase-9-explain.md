# Phase 9: timings

Synthetic data: 1,000,000 answers; the timed student has 10 attempts (500 answers) analysed. One laptop, Docker, warm cache: orders of magnitude, **not capacity**.

## 1. Readiness (`GET /readiness`, computed and stored each call)
median **60.7 ms**, max 68.2 ms over 5 calls; 10 SQL statements per call. Slowest distinct statements (median over the calls):

- 44.7 ms: `INSERT INTO readiness_snapshots (user_id, exam_id, snapshot_date, algorithm_version, param`
- 1.3 ms: `SELECT count(*) AS count_1, count(*) FILTER (WHERE attempt_answers.is_correct IS true) AS `
- 1.1 ms: `SELECT exams.category_id, exams.slug, exams.name, exams.short_name, exams.conducting_body,`
- 1.0 ms: `SELECT readiness_snapshots.user_id, readiness_snapshots.exam_id, readiness_snapshots.snaps`
- 0.8 ms: `SELECT exam_syllabus_topics.topic_id, sum(exam_syllabus_topics.weightage) AS sum_1 FROM ex`
- 0.7 ms: `SELECT test_attempts.id, test_attempts.submitted_at, test_attempts.score_pct FROM test_att`

## 2. Study-plan creation (`POST /study-plans`, 60 days, full syllabus)
median **67.2 ms**, max 73.7 ms; 12 SQL statements per call (one is the large insert of the plan row).

## 3. Prerequisite graph at 20,000 edges over 5,057 topics
loading every edge: median **31.7 ms** (done once per adaptive request, plan creation and prerequisite edit); `with_foundations` for a 10-question test over that graph: 26.4 ms (the prerequisite index is built once per call; before 9.4 it was rebuilt once per weak planned topic and took about twice as long, 49 ms).

