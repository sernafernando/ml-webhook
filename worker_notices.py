"""The second program: finishes the ML notices that /webhook stored in `ml_notice_queue`.

It never calls Mercado Libre nor touches the token: it asks app.py (`/api/ml/activity/resolve`), whose line gives these
calls the turns Pricing leaves free. A notice leaves the queue in the same transaction that writes its `ml_activity` row,
so killing either program at any point repeats work, never loses it.

    python worker_notices.py                   # the service; only one runs
    python worker_notices.py --close-pending   # before going back to a version without this program: see README
"""

import sys
import threading
import time
from datetime import datetime

import psycopg2
import requests

import app
from app import db_cursor

APP_URL = app.os.getenv("ML_WEBHOOK_LOCAL_URL", f"http://127.0.0.1:{app.os.getenv('PORT', '3000')}")
ML_THREADS = 3
LEASE_SECONDS = 180  # longer than app.py can take to answer one resolve
RESOLVE_TIMEOUT = (5, 150)
MAX_ATTEMPTS = 8
IDLE_SECONDS = 0.5
# Any constant: `ml_activity` ids must become visible in order, or a reader with a cursor skips the late one.
ACTIVITY_ORDER_LOCK = 7310425


class AppDown(Exception):
    """app.py is not running (a restart): it says nothing about the notice."""


_news = threading.Event()
_last_topic = None


def _claim(cur, needs_ml):
    cur.execute(
        """
        UPDATE ml_notice_queue SET attempts = attempts + 1, next_try_at = NOW() + %s * interval '1 second'
        WHERE id = (SELECT id FROM ml_notice_queue WHERE needs_ml = %s AND next_try_at <= NOW()
                    ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
        RETURNING id, webhook_id, topic, resource, sent, attempts
        """,
        (LEASE_SECONDS, needs_ml),
    )
    return cur.fetchone()


def _known_order(cur, topic, resource):
    """The order of a shipment we already looked at: it never changes, so ML is not asked again."""
    if topic != "shipments":
        return None
    cur.execute("SELECT extra_data->>'order_id' FROM ml_previews WHERE resource = %s", (resource,))
    row = cur.fetchone()
    return int(row[0]) if row and row[0] and row[0].isdigit() else None


def _resolve(topic, resource):
    """(order_id, pack_id), or None when ML could not answer now."""
    try:
        res = requests.get(
            f"{APP_URL}/api/ml/activity/resolve", params={"topic": topic, "resource": resource}, timeout=RESOLVE_TIMEOUT
        )
        if res.status_code == 400:  # not a notice app.py can look up: asking again changes nothing
            return None, None
        if res.status_code != 200:
            return None
        body = res.json()
        return body["order_id"], body["pack_id"]
    except requests.ConnectionError as error:
        raise AppDown from error
    except (requests.RequestException, ValueError, KeyError):
        return None


def _finish(job, order_id, pack_id):
    """Writes the activity and takes the notice out of the queue; one whose order does not fit is kept without it."""
    try:
        _write(job, order_id, pack_id)
    except psycopg2.DataError as error:
        print(f"worker_notices: {job[2]} {job[3]!r} kept without its order: {error}", flush=True)
        _write(job, None, None)


def _write(job, order_id, pack_id):
    job_id, webhook_id, topic, resource, sent, _ = job
    with db_cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (ACTIVITY_ORDER_LOCK,))
        cur.execute(
            """
            INSERT INTO ml_activity (webhook_id, topic, resource, order_id, pack_id, sent, occurred_at)
            VALUES (%s, %s, %s, %s, %s, %s, NOW()) ON CONFLICT (webhook_id) DO NOTHING
            """,
            (webhook_id, topic, resource, order_id, pack_id, sent),
        )
        cur.execute("DELETE FROM ml_notice_queue WHERE id = %s", (job_id,))


def process_one(needs_ml):
    """Finishes one stored notice. False when there is none due, or app.py is down."""
    global _last_topic
    with db_cursor() as cur:
        job = _claim(cur, needs_ml)
        known = _known_order(cur, job[2], job[3]) if job and needs_ml else None
    if job is None:
        return False
    job_id, _, topic, resource, _, attempts = job
    if not needs_ml:
        link = app._id_final(resource), None
    elif known is not None:
        link = known, None
    else:
        try:
            link = _resolve(topic, resource)
        except AppDown:
            with db_cursor() as cur:
                cur.execute(
                    "UPDATE ml_notice_queue SET attempts = attempts - 1, next_try_at = NOW() + interval '5 seconds' WHERE id = %s",
                    (job_id,),
                )
            return False
        if link is None and attempts < MAX_ATTEMPTS:
            with db_cursor() as cur:
                cur.execute(
                    "UPDATE ml_notice_queue SET next_try_at = NOW() + %s * interval '1 second' WHERE id = %s",
                    (min(300, 5 * 2**attempts), job_id),
                )
            return True
    _finish(job, *(link or (None, None)))
    _last_topic = topic
    _news.set()
    return True


def _loop(needs_ml):
    while True:
        try:
            if not process_one(needs_ml):
                time.sleep(IDLE_SECONDS)
        except Exception as error:  # the program must outlive a restart of the database
            print(f"worker_notices: {type(error).__name__}: {error}", flush=True)
            time.sleep(2)


def _ping_once():
    """One "there is news" for everything finished meanwhile; Pricing pulls the rest by cursor."""
    app.notificar_actividad(_last_topic)
    last = app._ultimo_ping
    if last:
        # ping-status answers from app.py, another process.
        with db_cursor() as cur:
            cur.execute(
                """
                INSERT INTO ml_activity_ping (id, sent_at, topic, status, error) VALUES (1, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET sent_at = EXCLUDED.sent_at, topic = EXCLUDED.topic,
                    status = EXCLUDED.status, error = EXCLUDED.error
                """,
                (datetime.fromisoformat(last["cuando"]), last["topic"], last["status"], last["error"]),
            )


def _ping_loop():
    while True:
        _news.wait()
        _news.clear()
        try:
            _ping_once()
        except Exception as error:
            print(f"worker_notices: ping: {type(error).__name__}: {error}", flush=True)
        time.sleep(1)


def take_back():
    """Only one of these runs: whatever a killed one had in hand is due again now, not when its lease ends."""
    with db_cursor() as cur:
        cur.execute("UPDATE ml_notice_queue SET next_try_at = NOW() WHERE next_try_at > NOW()")


def close_pending():
    """Leaves the queue empty without asking ML: each notice is kept without its order, for backfill_activity_links.py."""
    closed = 0
    while True:
        with db_cursor() as cur:
            cur.execute(
                "SELECT id, webhook_id, topic, resource, sent, attempts FROM ml_notice_queue ORDER BY id LIMIT 500"
            )
            jobs = cur.fetchall()
        if not jobs:
            return closed
        for job in jobs:
            _finish(job, app._id_final(job[3]) if job[2] == "orders_v2" else None, None)
        closed += len(jobs)


def main():
    if "--close-pending" in sys.argv[1:]:
        print(f"worker_notices: {close_pending()} notices closed without asking ML")
        return
    take_back()
    threads = [threading.Thread(target=_loop, args=(needs_ml,), daemon=True) for needs_ml in [False] + [True] * ML_THREADS]
    threads.append(threading.Thread(target=_ping_loop, daemon=True))
    for thread in threads:
        thread.start()
    print("worker_notices: running", flush=True)
    for thread in threads:
        thread.join()


if __name__ == "__main__":
    main()
