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

-- ADR-002 Exam events ------------------------------------------------------------------------
CREATE TABLE exam_events (
    id                 uuid PRIMARY KEY,
    exam_id            uuid NOT NULL REFERENCES exams (id) ON DELETE CASCADE,
    kind               text NOT NULL,
    title              text NOT NULL,
    starts_on          date NOT NULL,                   -- IST calendar date
    ends_on            date,
    certainty          text NOT NULL DEFAULT 'tentative',
    source_url         text NOT NULL,                   -- the official page; required
    source_checked_at  timestamptz NOT NULL,            -- when a person last confirmed it
    supersedes_id      uuid REFERENCES exam_events (id),
    status             text NOT NULL DEFAULT 'draft',
    created_by         uuid NOT NULL REFERENCES users (id),
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_exam_events_kind CHECK (kind IN (
        'notification', 'application_open', 'application_close', 'admit_card',
        'exam_date', 'answer_key', 'result')),
    CONSTRAINT ck_exam_events_certainty CHECK (certainty IN ('tentative', 'confirmed', 'cancelled')),
    CONSTRAINT ck_exam_events_status CHECK (status IN ('draft', 'published', 'retired')),
    CONSTRAINT ck_exam_events_dates CHECK (ends_on IS NULL OR ends_on >= starts_on),
    CONSTRAINT ck_exam_events_source_url CHECK (source_url ~ '^https://')
);
-- Query: upcoming events for an exam.
CREATE INDEX ix_exam_events_exam_id_starts_on ON exam_events (exam_id, starts_on)
    WHERE status = 'published';

-- ADR-003 Push notifications ------------------------------------------------------------------
CREATE TABLE push_devices (
    id            uuid PRIMARY KEY,
    user_id       uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    platform      text NOT NULL,
    token         text NOT NULL,
    app_version   text,
    registered_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at  timestamptz NOT NULL DEFAULT now(),
    disabled_at   timestamptz,
    disabled_reason text,
    CONSTRAINT ck_push_devices_platform CHECK (platform IN ('android', 'ios', 'web')),
    CONSTRAINT ck_push_devices_disabled CHECK ((disabled_at IS NULL) = (disabled_reason IS NULL)),
    CONSTRAINT uq_push_devices_token UNIQUE (token)
);
CREATE INDEX ix_push_devices_user_id ON push_devices (user_id) WHERE disabled_at IS NULL;
CREATE TABLE notification_preferences (
    user_id   uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    category  text NOT NULL,
    channel   text NOT NULL,
    enabled   boolean NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, category, channel),
    CONSTRAINT ck_notification_preferences_category CHECK (category IN (
        'exam_events', 'revision_due', 'study_plan', 'current_affairs', 'offers')),
    CONSTRAINT ck_notification_preferences_channel CHECK (channel IN ('push', 'email'))
);
CREATE TABLE notification_deliveries (                  -- one row per (event, student, channel)
    event_id    uuid NOT NULL,
    user_id     uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    channel     text NOT NULL,
    category    text NOT NULL,
    status      text NOT NULL,
    attempted_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (event_id, user_id, channel),
    CONSTRAINT ck_notification_deliveries_status CHECK (status IN (
        'sent', 'skipped_preference', 'skipped_quiet_hours', 'skipped_cap', 'failed'))
);
-- Query: how many notifications did this student get today (the daily cap).
CREATE INDEX ix_notification_deliveries_user_id_attempted_at
    ON notification_deliveries (user_id, attempted_at DESC);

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
