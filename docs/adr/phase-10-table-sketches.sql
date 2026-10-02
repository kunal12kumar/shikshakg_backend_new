-- Phase 10 table SKETCHES. NOT migrations: nothing here is applied by Alembic, and nothing may be
-- built without the owner's go-ahead and the answers to the open questions in each ADR.
--
-- The file is kept honest by `scripts/check_phase10_sketches.py`, which runs it inside a
-- transaction against a migrated database and rolls back, so it always parses and always
-- references real tables (users, exams, subjects, topics, questions, user_exam_goals).
-- Conventions follow plan §7.1: uuid primary keys, timestamptz, lower-case snake_case, named
-- check constraints, exam isolation by an exam_id on every student-facing content row.

-- ADR-001 Current affairs ------------------------------------------------------------------
CREATE TABLE current_affairs_items (
    id             uuid PRIMARY KEY,
    event_date     date NOT NULL,                       -- when it happened (IST date)
    importance     smallint NOT NULL DEFAULT 2,         -- 1 background, 2 useful, 3 likely to be asked
    subject_id     uuid REFERENCES subjects (id),
    topic_id       uuid REFERENCES topics (id),
    source_name    text NOT NULL,                       -- who published it
    source_url     text NOT NULL,
    status         text NOT NULL DEFAULT 'draft',
    reviewed_by    uuid REFERENCES users (id),
    published_at   timestamptz,
    created_by     uuid NOT NULL REFERENCES users (id),
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_current_affairs_items_importance CHECK (importance BETWEEN 1 AND 3),
    CONSTRAINT ck_current_affairs_items_status CHECK (status IN ('draft', 'published', 'retired')),
    CONSTRAINT ck_current_affairs_items_published CHECK ((status = 'published') = (published_at IS NOT NULL)),
    CONSTRAINT ck_current_affairs_items_source_url CHECK (source_url ~ '^https://')
);
CREATE TABLE current_affairs_item_exams (               -- an item can matter to several exams
    item_id  uuid NOT NULL REFERENCES current_affairs_items (id) ON DELETE CASCADE,
    exam_id  uuid NOT NULL REFERENCES exams (id) ON DELETE CASCADE,
    PRIMARY KEY (exam_id, item_id)
);
CREATE INDEX ix_current_affairs_item_exams_item_id ON current_affairs_item_exams (item_id);
CREATE TABLE current_affairs_translations (
    item_id   uuid NOT NULL REFERENCES current_affairs_items (id) ON DELETE CASCADE,
    language  text NOT NULL,
    headline  text NOT NULL,
    summary   text NOT NULL,
    PRIMARY KEY (item_id, language)
);
-- Query: the feed for an exam, newest first.
CREATE INDEX ix_current_affairs_items_event_date ON current_affairs_items (event_date DESC, id)
    WHERE status = 'published';

-- ADR-002 Exam events: BUILT (migration de8c2bafcb43, app/modules/examevents). Removed from this
-- file so the sketches stay checkable against the real schema.

-- ADR-003 Push notifications: BUILT (migration 6b58c7161fa1, app/modules/notifications). Removed
-- from this file so the sketches stay checkable against the real schema.

-- ADR-004 More languages ------------------------------------------------------------------------
CREATE TABLE languages (
    code          text PRIMARY KEY,                     -- ISO 639-1, lower case
    name_english  text NOT NULL,
    name_native   text NOT NULL,
    enabled       boolean NOT NULL DEFAULT false,       -- off until its quality gates pass
    enabled_at    timestamptz,
    CONSTRAINT ck_languages_code CHECK (code ~ '^[a-z]{2}$'),
    CONSTRAINT ck_languages_enabled CHECK (enabled = (enabled_at IS NOT NULL))
);
CREATE TABLE language_quality_checks (                  -- the evidence that lets a language be enabled
    id           uuid PRIMARY KEY,
    language     text NOT NULL REFERENCES languages (code),
    check_name   text NOT NULL,                         -- 'embedding_recall', 'ocr_sample', 'ai_review_sample'
    measured     numeric(8, 4) NOT NULL,
    threshold    numeric(8, 4) NOT NULL,
    passed       boolean NOT NULL,
    details      jsonb NOT NULL DEFAULT '{}'::jsonb,
    measured_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_language_quality_checks_language ON language_quality_checks (language, measured_at DESC);
CREATE TABLE exam_languages (                           -- which languages an exam is offered in
    exam_id   uuid NOT NULL REFERENCES exams (id) ON DELETE CASCADE,
    language  text NOT NULL REFERENCES languages (code),
    PRIMARY KEY (exam_id, language)
);

-- ADR-005 Community (only if the owner decides to build it; see the ADR) --------------------------
CREATE TABLE community_posts (
    id            uuid PRIMARY KEY,
    exam_id       uuid NOT NULL REFERENCES exams (id) ON DELETE CASCADE,
    question_id   uuid REFERENCES questions (id) ON DELETE CASCADE,   -- discussion lives on a question
    parent_id     uuid REFERENCES community_posts (id) ON DELETE CASCADE,
    user_id       uuid NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    body          text NOT NULL,
    status        text NOT NULL DEFAULT 'pending',
    moderated_by  uuid REFERENCES users (id),
    moderated_at  timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_community_posts_status CHECK (status IN ('pending', 'visible', 'hidden', 'removed')),
    CONSTRAINT ck_community_posts_body CHECK (char_length(body) BETWEEN 1 AND 2000)
);
CREATE INDEX ix_community_posts_question_id ON community_posts (question_id, created_at)
    WHERE status = 'visible';
CREATE TABLE community_reports (
    id          uuid PRIMARY KEY,
    post_id     uuid NOT NULL REFERENCES community_posts (id) ON DELETE CASCADE,
    reporter_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    reason      text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz,
    CONSTRAINT uq_community_reports_post_id_reporter_id UNIQUE (post_id, reporter_id)
);

-- ADR-006 ML ranking ------------------------------------------------------------------------------
-- No new serving table. The existing recommendation_impressions already records what was shown,
-- the position, the score, the reason code, the algorithm version and the outcome. What the model
-- needs in addition is the PROBABILITY with which each item was shown (see the ADR), and a place
-- to record trained models and their offline evaluation:
CREATE TABLE ranking_models (
    id               uuid PRIMARY KEY,
    name             text NOT NULL,
    version          integer NOT NULL,
    trained_at       timestamptz NOT NULL DEFAULT now(),
    training_window  tstzrange NOT NULL,
    features         jsonb NOT NULL,                    -- the feature list and its order
    offline_metrics  jsonb NOT NULL,
    status           text NOT NULL DEFAULT 'candidate',
    CONSTRAINT ck_ranking_models_status CHECK (status IN ('candidate', 'shadow', 'live', 'retired')),
    CONSTRAINT uq_ranking_models_name_version UNIQUE (name, version)
);
