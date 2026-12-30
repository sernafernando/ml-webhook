"""ML's notices, from /webhook to `ml_activity`, against a real Postgres (see test_promos_updated_at_pg.py)."""

import os
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest

PG_URL = os.getenv("ML_WEBHOOK_TEST_PG_URL")

pytestmark = pytest.mark.skipif(not PG_URL, reason="ML_WEBHOOK_TEST_PG_URL no configurada")

try:
    import app as app_module
    import psycopg2
    import worker_notices
except Exception as exc:  # pragma: no cover
    pytestmark = pytest.mark.skip(reason=f"No se pudo importar: {exc}")

MIGRATIONS = Path(__file__).parents[2] / "migrations"
TABLES = """
CREATE TABLE webhooks (id BIGSERIAL PRIMARY KEY, topic TEXT, user_id BIGINT, resource TEXT, payload JSONB,
    webhook_id UUID UNIQUE, received_at TIMESTAMPTZ DEFAULT NOW());
CREATE TABLE webhook_latest (topic TEXT, resource TEXT, webhook_id UUID, received_at TIMESTAMPTZ, payload JSONB,
    PRIMARY KEY (topic, resource));
CREATE TABLE ml_previews (resource TEXT PRIMARY KEY, extra_data JSONB);
"""


def _migration(name):
    lines = (MIGRATIONS / name).read_text().splitlines()
    return "\n".join(line for line in lines if not line.startswith("GRANT"))


@pytest.fixture
def pg(monkeypatch):
    schema = f"notices_{uuid.uuid4().hex[:8]}"
    admin = psycopg2.connect(PG_URL)
    admin.autocommit = True

    def run(sql, params=None):
        with admin.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else None

    run(f"CREATE SCHEMA {schema}")
    run(f"SET search_path TO {schema}")
    run(TABLES)
    run(_migration("20260908_01_add_ml_activity.sql"))
    run(_migration("20261230_01_add_ml_notice_queue.sql"))

    @contextmanager
    def cursor():
        conn = psycopg2.connect(PG_URL, options=f"-csearch_path={schema}")
        try:
            with conn, conn.cursor() as cur:
                yield cur
        finally:
            conn.close()

    monkeypatch.setattr(app_module, "db_cursor", cursor)
    monkeypatch.setattr(worker_notices, "db_cursor", cursor)
    monkeypatch.setattr(app_module, "DEBUG_WEBHOOK", False)
    monkeypatch.setattr(app_module, "WEBHOOK_PREVIEW_ASYNC", True)
    previews = []
    monkeypatch.setattr(app_module, "_enqueue_preview_job", lambda resource: previews.append(resource) or (True, None))
    run.previews = previews
    try:
        yield run
    finally:
        run(f"DROP SCHEMA {schema} CASCADE")
        admin.close()


@pytest.fixture
def client(pg):
    with app_module.app.test_client() as c:
        yield c


def _notice(topic, resource):
    return {"_id": str(uuid.uuid4()), "topic": topic, "resource": resource, "user_id": 1, "sent": "2026-12-29T14:05:40Z"}


def _no_ml(*_args, **_kwargs):
    pytest.fail("nothing may be asked here")


def _activity(pg):
    return pg("SELECT topic, resource, order_id, pack_id, sent FROM ml_activity ORDER BY id")


def _due_now(pg):
    pg("UPDATE ml_notice_queue SET next_try_at = NOW()")


def test_the_webhook_stores_the_notice_and_answers_without_asking_ml(pg, client, monkeypatch):
    monkeypatch.setattr(app_module, "ml_api_get", _no_ml)

    answer = client.post("/webhook", json=_notice("shipments", "/shipments/1001"))

    assert answer.status_code == 200
    assert pg("SELECT topic, resource, sent, needs_ml FROM ml_notice_queue") == [
        ("shipments", "/shipments/1001", "2026-12-29T14:05:40Z", True)
    ]
    assert _activity(pg) == []
    assert pg.previews == ["/shipments/1001"]


def test_a_notice_that_is_not_of_a_sale_is_stored_and_not_queued(pg, client):
    assert client.post("/webhook", json=_notice("items", "/items/MLA1")).status_code == 200

    assert pg("SELECT count(*) FROM webhooks") == [(1,)]
    assert pg("SELECT count(*) FROM ml_notice_queue") == [(0,)]


def test_a_notice_sent_again_does_nothing(pg, client):
    notice = _notice("shipments", "/shipments/1001")
    client.post("/webhook", json=notice)
    pg("DELETE FROM ml_notice_queue")  # finished meanwhile

    assert client.post("/webhook", json=notice).status_code == 200

    assert pg("SELECT count(*) FROM ml_notice_queue") == [(0,)]
    assert pg.previews == ["/shipments/1001"]


def test_a_notice_that_cannot_be_queued_is_not_half_stored_and_ml_sends_it_again(pg, client):
    pg("ALTER TABLE ml_notice_queue RENAME TO gone")

    assert client.post("/webhook", json=_notice("shipments", "/shipments/1001")).status_code == 503

    assert pg("SELECT count(*) FROM webhooks") == [(0,)]
    assert pg.previews == []


def test_failing_to_write_the_latest_does_not_undo_the_notice(pg, client):
    pg("DROP TABLE webhook_latest")

    assert client.post("/webhook", json=_notice("shipments", "/shipments/1001")).status_code == 200

    assert pg("SELECT count(*) FROM webhooks") == [(1,)]
    assert pg("SELECT count(*) FROM ml_notice_queue") == [(1,)]


def test_a_notice_without_resource_is_stored(pg, client):
    assert client.post("/webhook", json=_notice("shipments", None)).status_code == 200


def test_a_sale_never_waits_for_ml(pg, client, monkeypatch):
    monkeypatch.setattr(worker_notices, "_resolve", _no_ml)
    client.post("/webhook", json=_notice("shipments", "/shipments/1001"))
    client.post("/webhook", json=_notice("orders_v2", "/orders/2000000000000001"))

    assert worker_notices.process_one(needs_ml=False)
    assert not worker_notices.process_one(needs_ml=False)

    assert _activity(pg) == [("orders_v2", "/orders/2000000000000001", 2000000000000001, None, "2026-12-29T14:05:40Z")]


def test_a_shipment_we_already_looked_at_costs_no_call(pg, client, monkeypatch):
    monkeypatch.setattr(worker_notices, "_resolve", _no_ml)
    pg("""INSERT INTO ml_previews VALUES ('/shipments/1001', '{"order_id": 2000000000000007}')""")
    client.post("/webhook", json=_notice("shipments", "/shipments/1001"))

    assert worker_notices.process_one(needs_ml=True)

    assert _activity(pg)[0][2] == 2000000000000007
    assert pg("SELECT count(*) FROM ml_notice_queue") == [(0,)]


def test_the_order_of_a_new_shipment_is_asked_to_app(pg, client, monkeypatch):
    asked = []
    monkeypatch.setattr(worker_notices, "_resolve", lambda *a: asked.append(a) or (55, None))
    pg("INSERT INTO ml_previews VALUES ('/shipments/1001', '{}')")
    client.post("/webhook", json=_notice("shipments", "/shipments/1001"))

    worker_notices.process_one(needs_ml=True)

    assert asked == [("shipments", "/shipments/1001")]
    assert _activity(pg)[0][2] == 55


def test_when_ml_cannot_answer_it_is_tried_later_and_in_the_end_kept_without_its_order(pg, client, monkeypatch):
    monkeypatch.setattr(worker_notices, "_resolve", lambda *_: None)
    client.post("/webhook", json=_notice("shipments", "/shipments/1001"))

    assert worker_notices.process_one(needs_ml=True)
    assert not worker_notices.process_one(needs_ml=True)  # not due yet
    assert _activity(pg) == []
    for _ in range(worker_notices.MAX_ATTEMPTS - 1):
        _due_now(pg)
        worker_notices.process_one(needs_ml=True)

    assert _activity(pg) == [("shipments", "/shipments/1001", None, None, "2026-12-29T14:05:40Z")]
    assert pg("SELECT count(*) FROM ml_notice_queue") == [(0,)]


def test_an_order_that_does_not_fit_does_not_block_the_queue(pg, client, monkeypatch):
    monkeypatch.setattr(worker_notices, "_resolve", lambda *_: (10**30, None))
    client.post("/webhook", json=_notice("shipments", "/shipments/1001"))

    worker_notices.process_one(needs_ml=True)

    assert _activity(pg)[0][2] is None


def test_an_outage_of_app_uses_up_no_attempt(pg, client, monkeypatch):
    def refused(*_args, **_kwargs):
        raise worker_notices.requests.ConnectionError("refused")

    monkeypatch.setattr(worker_notices.requests, "get", refused)
    client.post("/webhook", json=_notice("shipments", "/shipments/1001"))

    for _ in range(worker_notices.MAX_ATTEMPTS + 1):
        _due_now(pg)
        assert not worker_notices.process_one(needs_ml=True)  # False: the loop rests before the next one

    assert _activity(pg) == []
    assert pg("SELECT attempts, next_try_at > NOW() FROM ml_notice_queue") == [(0, True)]


def test_a_notice_app_refuses_is_not_retried(pg, client, monkeypatch):
    monkeypatch.setattr(worker_notices.requests, "get", lambda *a, **k: _Answer(400))
    client.post("/webhook", json=_notice("shipments", None))

    assert worker_notices.process_one(needs_ml=True)

    assert [row[2] for row in _activity(pg)] == [None]


def test_what_a_killed_program_had_in_hand_is_done_again_when_it_starts(pg, client, monkeypatch):
    client.post("/webhook", json=_notice("shipments", "/shipments/1001"))
    monkeypatch.setattr(worker_notices, "_resolve", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        worker_notices.process_one(needs_ml=True)
    monkeypatch.setattr(worker_notices, "_resolve", lambda *_: (55, None))
    assert not worker_notices.process_one(needs_ml=True)

    worker_notices.take_back()

    assert worker_notices.process_one(needs_ml=True)
    assert _activity(pg)[0][2] == 55


def test_close_pending_empties_the_queue_without_asking_ml(pg, client, monkeypatch):
    monkeypatch.setattr(worker_notices, "_resolve", _no_ml)
    client.post("/webhook", json=_notice("shipments", "/shipments/1001"))
    client.post("/webhook", json=_notice("orders_v2", "/orders/2000000000000001"))
    client.post("/webhook", json=_notice("orders_v2", f"/orders/{10**30}"))  # does not fit in the column

    assert worker_notices.close_pending() == 3

    assert [row[2] for row in _activity(pg)] == [None, 2000000000000001, None]
    pg(_migration("down/20261230_01_add_ml_notice_queue.sql"))


def test_going_back_does_not_drop_notices_still_waiting(pg, client):
    client.post("/webhook", json=_notice("shipments", "/shipments/1001"))

    with pytest.raises(psycopg2.errors.RaiseException):
        pg(_migration("down/20261230_01_add_ml_notice_queue.sql"))

    assert pg("SELECT count(*) FROM ml_notice_queue") == [(1,)]


def test_the_status_says_how_late_the_notices_are(pg, client):
    assert client.get("/api/ml/queue-status").get_json()["notices"] == {"pending": 0, "retrying": 0, "oldest_seconds": 0}
    client.post("/webhook", json=_notice("shipments", "/shipments/1001"))
    pg("UPDATE ml_notice_queue SET received_at = NOW() - interval '400 seconds', attempts = 2")

    status = client.get("/api/ml/queue-status").get_json()

    assert status["notices"]["pending"] == status["notices"]["retrying"] == 1
    assert 400 <= status["notices"]["oldest_seconds"] < 410
    assert status["line"]["waiting"] == 0


class _Answer:
    def __init__(self, status_code, body=None):
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body


def test_the_ping_goes_out_from_the_program_and_app_shows_how_it_went(pg, client, monkeypatch):
    monkeypatch.setattr(app_module, "_ultimo_ping", None)
    monkeypatch.setattr(app_module, "ACTIVITY_PING_URL", "https://pricing/ping")
    monkeypatch.setattr(app_module.requests, "post", lambda *a, **k: _Answer(401))
    client.post("/webhook", json=_notice("orders_v2", "/orders/1"))
    worker_notices.process_one(needs_ml=False)

    worker_notices._ping_once()
    worker_notices._ping_once()  # the row is replaced
    monkeypatch.setattr(app_module, "_ultimo_ping", None)  # app.py is another process

    last = client.get("/api/ml/activity/ping-status").get_json()["ultimo"]
    assert (last["status"], last["topic"]) == (401, "orders_v2")


@pytest.mark.parametrize("status", [401, 429, 500])
def test_resolve_says_not_now_when_ml_cannot_answer(client, monkeypatch, status):
    monkeypatch.setattr(app_module, "get_token", lambda: "TOKEN")
    monkeypatch.setattr(app_module, "ml_api_get", lambda *a, **k: _Answer(status))

    answer = client.get("/api/ml/activity/resolve?topic=shipments&resource=/shipments/1001")

    assert answer.status_code == 503


def test_resolve_says_not_now_without_a_token(client, monkeypatch):
    monkeypatch.setattr(app_module, "get_token", lambda: (_ for _ in ()).throw(RuntimeError("refused")))
    monkeypatch.setattr(app_module, "ml_api_get", _no_ml)

    assert client.get("/api/ml/activity/resolve?topic=shipments&resource=/shipments/1001").status_code == 503


def test_resolve_gives_the_order(client, monkeypatch):
    monkeypatch.setattr(app_module, "get_token", lambda: "TOKEN")
    monkeypatch.setattr(app_module, "ml_api_get", lambda *a, **k: _Answer(200, {"order_id": 9}))

    answer = client.get("/api/ml/activity/resolve?topic=shipments&resource=/shipments/1001")

    assert answer.get_json() == {"order_id": 9, "pack_id": None}
    assert client.get("/api/ml/activity/resolve?topic=items&resource=/items/MLA1").status_code == 400
