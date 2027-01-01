"""Live PostgreSQL check of the dashboard logouts clean-up (skipped without a DSN)."""

from tests.cogs.test_birthdays_pg import pool, pytestmark  # noqa: F401

from tools import retention


async def test_a_logout_is_kept_while_a_session_could_still_be_refused(pool):  # noqa: F811
    await pool.executemany(
        "INSERT INTO dashboard_logouts (user_id, valid_after)"
        " VALUES ($1, now() - $2 * interval '1 hour')",
        [(1, 0), (2, 23), (3, 25)],
    )

    assert await retention.prune_dashboard_logouts(pool) == 1

    rows = await pool.fetch("SELECT user_id FROM dashboard_logouts ORDER BY user_id")
    assert [row["user_id"] for row in rows] == [1, 2]
