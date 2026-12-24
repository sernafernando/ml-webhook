"""What pricing-app's scheduler relies on: the shipping-cost sweep in small batches, and honest exit codes."""

import json
import socket
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import sweep_pxq_tiers
import sweep_shipping_costs

try:
    import app as app_module
    import backfill_promotions
except Exception as exc:  # pragma: no cover
    app_module = backfill_promotions = None
    pytestmark = pytest.mark.skip(reason=f"No se pudo importar app.py: {exc}")

ITEM = json.loads((Path(__file__).parent / "fixtures/shipping_brackets_real.json").read_text())
NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)


class _Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


class _Conn:
    """The dedicated connection of the sweep. `ages`: hours since each MLA's cost was stored."""

    def __init__(self, ages):
        self.ages = ages
        self.rows = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.rows = []
        if "FROM ml_seller_shipping_costs" in sql:
            mlas, hours = params[-1], int(params[0])
            self.rows = [(m, NOW - timedelta(hours=self.ages[m]), self.ages[m] < hours)
                         for m in mlas if m in self.ages]

    def fetchall(self):
        return self.rows

    def commit(self):
        pass

    rollback = close = commit


@pytest.fixture
def sweep(monkeypatch):
    """Runs a sweep over `active` and returns the MLAs it quoted and the ones it stored."""

    def run(active, ages, limit=None, min_age_hours=0, limited=(), no_cost=(), flush_error=None, listing=200):
        quoted, stored = [], []

        def quote(mla, *_a, stop_on_429=False, **_k):
            quoted.append(mla)
            if mla in limited and stop_on_429:
                raise app_module.RateLimited(mla)
            if mla in limited or mla in no_cost:
                return None
            return {"seller_id": 1, "list_cost": 1, "currency_id": "ARS", "billable_weight": 1,
                    "raw_payload": {}, "sale_price": 1, "cost_by_bracket": []}

        def store(_cur, _sql, rows, **_k):
            if flush_error:
                raise flush_error
            stored.extend(row[0] for row in rows)

        @contextmanager
        def seller():
            class Cur:
                def execute(self, *a):
                    pass

                def fetchone(self):
                    return (1,)
            yield Cur()

        monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql://fake")
        monkeypatch.setattr(app_module, "db_cursor", seller)
        monkeypatch.setattr(app_module, "get_token", lambda: "T")
        monkeypatch.setattr(app_module.psycopg2, "connect", lambda *a, **k: _Conn(ages))
        monkeypatch.setattr(app_module, "ml_api_get",
                            lambda url, **k: _Resp(listing, {"results": list(active), "scroll_id": None}))
        monkeypatch.setattr(app_module, "_items_for_shipping", lambda mlas, headers: {})
        monkeypatch.setattr(app_module, "_quote_seller_shipping", quote)
        monkeypatch.setattr(app_module, "execute_values", store)
        app_module._sweep_state.update(processed=0, skipped=0, errors=0, running=True, stopped=None, rate_limited=False)
        app_module._sweep_seller_shipping_costs(limit, False, min_age_hours)
        return quoted, stored

    app_module._shipping_failed_at.clear()
    yield run
    app_module._shipping_failed_at.clear()


def test_a_batch_takes_the_oldest_first_and_the_ones_never_stored_before_them(sweep):
    ages = {"A": 100, "B": 300, "C": 5, "D": 200}
    quoted, stored = sweep(["A", "B", "C", "D", "NEW"], ages, limit=3, min_age_hours=72)
    assert quoted == stored == ["NEW", "B", "D"]
    assert app_module._sweep_state["skipped"] == 1  # C


def test_the_limit_never_repeats_the_first_ones_of_the_list(sweep):
    """It used to cut ML's list before looking at the ages: every batch was the same first ones."""
    assert sweep(["A", "B", "C"], {"A": 1, "B": 1, "C": 90}, limit=1, min_age_hours=72)[0] == ["C"]


def test_the_ones_ml_has_no_cost_for_leave_their_place_to_the_next_ones(sweep):
    """Never stored, they would be first in every batch, and with enough of them no other cost would be read."""
    batch = {"limit": 2, "min_age_hours": 72, "no_cost": ["BAD1", "BAD2"]}
    active, ages = ["BAD1", "BAD2", "C", "D"], {"C": 100, "D": 90}
    assert sweep(active, ages, **batch) == (["BAD1", "BAD2"], [])
    assert sweep(active, ages, **batch) == (["C", "D"], ["C", "D"])
    assert app_module._sweep_state["skipped"] == 2

    for mla in ("BAD1", "BAD2"):
        app_module._shipping_failed_at[mla] -= app_module.SHIPPING_RETRY_HOURS * 3600 + 1
    assert sweep(active, ages, **batch)[0] == ["BAD1", "BAD2"]  # a day later it tries again


def test_a_full_sweep_by_hand_also_reads_the_ones_that_failed(sweep):
    sweep(["BAD"], {}, no_cost=["BAD"])
    assert sweep(["BAD"], {}) == (["BAD"], ["BAD"])
    assert "BAD" not in app_module._shipping_failed_at


def test_without_a_limit_it_does_every_one(sweep):
    assert sorted(sweep(["A", "B", "C"], {"A": 1}, limit=None)[1]) == ["A", "B", "C"]


def test_it_stops_when_ml_says_too_many_requests_and_keeps_what_it_had(sweep):
    quoted, stored = sweep(["A", "B", "C"], {"A": 90, "B": 80, "C": 70}, limited=["B"])
    assert (quoted, stored) == (["A", "B"], ["A"])
    state = app_module._sweep_state
    assert (state["rate_limited"], state["stopped"], state["errors"]) == (True, None, 0)


@pytest.mark.parametrize(("listing", "rate_limited"), [(429, True), (500, False)])
def test_the_listing_can_also_get_a_429(listing, rate_limited, sweep):
    assert sweep(["A"], {}, listing=listing) == ([], [])
    assert app_module._sweep_state["rate_limited"] == rate_limited
    assert bool(app_module._sweep_state["stopped"]) != rate_limited


def test_what_it_had_before_a_429_and_could_not_store_is_told(sweep):
    sweep(["A", "B"], {"A": 90, "B": 80}, limited=["B"], flush_error=RuntimeError("db"))
    assert app_module._sweep_state["stopped"]


def test_a_batch_that_is_not_stored_is_told(sweep):
    sweep(["A"], {}, flush_error=RuntimeError("db"))
    assert app_module._sweep_state["stopped"]


@pytest.mark.parametrize(("limited", "webhook_price"), [("/shipping_options/free", None), ("/sale_price", "item")])
def test_a_429_of_ml_ends_the_quote_of_a_sweep_and_not_the_one_of_a_webhook(limited, webhook_price, monkeypatch):
    """With the sale price missing, the list price would be stored as if it were the current one."""
    item = ITEM["MLA1173065146"]["item"]
    body = {"coverage": {"all_country": {"list_cost": 1, "currency_id": "ARS", "billable_weight": 1}}, "amount": 5}
    monkeypatch.setattr(app_module, "ml_api_get",
                        lambda url, **k: _Resp(429 if url.endswith(limited) else 200, body))
    with pytest.raises(app_module.RateLimited):
        app_module._quote_seller_shipping("MLA1", item, {}, stop_on_429=True)
    quote = app_module._quote_seller_shipping("MLA1", item, {})
    assert (quote and quote["sale_price"]) == (webhook_price and item["price"])


@pytest.mark.parametrize(("state", "code", "warned"), [
    ({"processed": 100, "errors": 0, "stopped": None}, 0, False),
    ({"processed": 97, "errors": 3, "stopped": None}, 0, False),  # a few publications ML has no cost for
    ({"processed": 50, "errors": 50}, 1, False),
    ({"processed": 0, "errors": 1}, 1, False),
    ({"processed": 40, "errors": 1, "stopped": "a batch was not stored"}, 1, False),
    ({"processed": 0, "errors": 0}, 0, False),  # nothing old enough
    # a failed run is retried in 5 minutes, and that would ask ML for the whole listing again
    ({"processed": 40, "errors": 0, "stopped": None, "rate_limited": True}, 0, True),
    ({"processed": 0, "errors": 2, "stopped": None, "rate_limited": True}, 0, True),
    ({"processed": 40, "errors": 1, "stopped": "a batch was not stored", "rate_limited": True}, 1, False),
])
def test_the_exit_code_of_the_shipping_sweep(state, code, warned, monkeypatch, capsys):
    answers = iter([(202, {}), (200, {"running": False, **state})])
    monkeypatch.setattr(sweep_shipping_costs, "http_get", lambda url: next(answers))
    monkeypatch.setattr(sweep_shipping_costs.time, "sleep", lambda s: None)
    monkeypatch.setattr("sys.argv", ["sweep_shipping_costs.py", "--limit", "100"])
    assert sweep_shipping_costs.main() == code
    assert ("WARNING" in capsys.readouterr().out) == warned


@pytest.mark.parametrize(("state", "code", "warned"), [
    ({"processed": 8500, "errors": 0, "total_enumerated": 8500}, 0, False),
    ({"processed": 8495, "errors": 5, "total_enumerated": 8500}, 0, True),  # 19 of 45 nights had 1 to 5
    ({"processed": 95, "errors": 5, "total_enumerated": 100}, 0, True),
    ({"processed": 94, "errors": 6, "total_enumerated": 100}, 1, False),
    ({"processed": 0, "errors": 1, "total_enumerated": 0}, 1, False),
    ({"processed": 0, "errors": 0, "total_enumerated": 0}, 1, False),  # ML gave no publication at all
    ({"processed": 0, "errors": 0, "skipped": 100, "total_enumerated": 100}, 0, False),  # all of them recent
    ({"processed": 8000, "errors": 1, "total_enumerated": 8500, "stopped": "a batch was not stored"}, 1, False),
])
def test_the_exit_code_of_the_pxq_sweep(state, code, warned, monkeypatch, capsys):
    answers = iter([(202, {}), (200, {"running": False, **state})])
    monkeypatch.setattr(sweep_pxq_tiers, "http_get", lambda url: next(answers))
    monkeypatch.setattr(sweep_pxq_tiers.time, "sleep", lambda s: None)
    monkeypatch.setattr("sys.argv", ["sweep_pxq_tiers.py", "--min-age-hours", "20"])
    assert sweep_pxq_tiers.main() == code
    assert ("WARNING" in capsys.readouterr().out) == warned


@pytest.fixture
def promotions(monkeypatch):
    """Two promotions of the seller; `answer(resource, params)` is ML."""

    def use(answer, seller=1):
        @contextmanager
        def cursor():
            class Cur:
                rowcount = 0

                def execute(self, *a):
                    pass

                def fetchone(self):
                    return (NOW,)
            yield Cur()

        monkeypatch.setattr(backfill_promotions, "db_cursor", cursor)
        monkeypatch.setattr(backfill_promotions, "_promos_seller_id", lambda: seller)
        monkeypatch.setattr(backfill_promotions, "_persist_promotions", lambda d: None)
        monkeypatch.setattr(backfill_promotions, "_persist_promo_items", lambda *a: None)
        monkeypatch.setattr(backfill_promotions, "_promos_api_get", answer)

    return use


def _ml(list_status=200, broken=()):
    def answer(resource, params):
        if "/users/" in resource:
            promos = [{"id": f"P{n}", "type": "DEAL"} for n in range(4)]
            return _Resp(list_status, {"results": promos, "paging": {"total": 4}})
        return _Resp(500 if resource.split("/")[3] in broken else 200, {"results": []})
    return answer


@pytest.mark.parametrize(("ml", "seller", "code"), [
    (_ml(), 1, 0),
    (_ml(broken=["P1"]), 1, 0),  # the next run does it
    (_ml(broken=["P1", "P2"]), 1, 1),
    (_ml(list_status=401), 1, 1),
    (_ml(), None, 1),
])
def test_the_exit_code_of_the_promotions_backfill(ml, seller, code, promotions):
    promotions(ml, seller)
    assert backfill_promotions.main() == code


def test_two_backfills_never_run_at_once(promotions):
    calls = []
    promotions(lambda *a: calls.append(a))
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as other:
        other.bind(backfill_promotions.LOCK_NAME)
        assert backfill_promotions.main() == 75
    assert calls == []
