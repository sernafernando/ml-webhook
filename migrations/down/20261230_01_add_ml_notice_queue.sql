-- Down of migrations/20261230_01_add_ml_notice_queue.sql.
-- Run ONLY after the previous app.py is running and `worker_notices.py --close-pending` left the queue empty.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM ml_notice_queue) THEN
        RAISE EXCEPTION 'ml_notice_queue still has notices: run worker_notices.py --close-pending first';
    END IF;
END $$;
DROP TABLE ml_notice_queue;
DROP TABLE IF EXISTS ml_activity_ping;
