"""Which shipping costs the sweep takes as old, against a real Postgres (see test_promos_updated_at_pg.py)."""

import os

import pytest

PG_URL = os.getenv("ML_WEBHOOK_TEST_PG_URL")

pytestmark = pytest.mark.skipif(not PG_URL, reason="ML_WEBHOOK_TEST_PG_URL no configurada")

try:
    import app as app_module
    import psycopg2
except Exception as exc:  # pragma: no cover
    pytestmark = pytest.mark.skip(reason=f"No se pudo importar: {exc}")


@pytest.mark.parametrize(("min_age_hours", "fresh"), [(72, {"NEW"}), (0, set())])
def test_the_age_of_each_stored_cost(min_age_hours, fresh):
    conn = psycopg2.connect(PG_URL)
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE ml_seller_shipping_costs (mla_id TEXT PRIMARY KEY, fetched_at TIMESTAMPTZ)"
                        " ON COMMIT DROP")
            cur.execute("INSERT INTO ml_seller_shipping_costs VALUES ('OLD', NOW() - interval '80 hours'),"
                        " ('NEW', NOW() - interval '1 hour'), ('OTHER', NOW()), ('NULL', NULL)")
            found, stored_at = app_module._stored_shipping_costs(cur, ["OLD", "NEW", "NULL", "MISSING"], min_age_hours)
        assert found == fresh
        assert sorted(stored_at, key=stored_at.get) == ["OLD", "NEW"]
    finally:
        conn.rollback()
        conn.close()
