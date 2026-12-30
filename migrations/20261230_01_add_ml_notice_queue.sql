-- ML's notices that /webhook stored and worker_notices.py still has to finish.
-- Run it BEFORE restarting app.py: the new /webhook writes the notice and its row here together, and without the table
-- it stores neither and answers 503 (ML sends the notice again for about an hour).
CREATE TABLE IF NOT EXISTS ml_notice_queue (
    id          BIGSERIAL PRIMARY KEY,
    webhook_id  TEXT UNIQUE,
    topic       TEXT NOT NULL,
    resource    TEXT NOT NULL,
    sent        TEXT,
    -- FALSE: a sale, whose order is in the path. They have their own thread and never wait for ML.
    needs_ml    BOOLEAN NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    next_try_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ml_notice_queue_due ON ml_notice_queue (needs_ml, id);

-- How the last ping to Pricing went: worker_notices.py sends it and app.py shows it (/api/ml/activity/ping-status).
CREATE TABLE IF NOT EXISTS ml_activity_ping (
    id      INTEGER PRIMARY KEY CHECK (id = 1),
    sent_at TIMESTAMPTZ NOT NULL,
    topic   TEXT,
    status  INTEGER,
    error   TEXT
);

GRANT SELECT, INSERT, UPDATE, DELETE ON ml_notice_queue, ml_activity_ping TO mluser;
GRANT USAGE, SELECT ON SEQUENCE ml_notice_queue_id_seq TO mluser;
