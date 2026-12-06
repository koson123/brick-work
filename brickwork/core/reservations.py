"""Loose stock promised to an active build, kept in the collection database."""

PREFIX = 'build-plan:'


def held(db, stock_id=None):
    """Reserved quantities by stock row, including reservations from every active build."""
    return dict(db.execute("""
        SELECT pick.key, SUM(json_extract(pick.value, '$.quantity'))
        FROM main.setting AS plan JOIN json_each(plan.value, '$.picks') AS pick
        WHERE plan.key GLOB 'build-plan:*'
          AND json_extract(plan.value, '$.status') = 'active'
          AND (? IS NULL OR pick.key = ?)
        GROUP BY pick.key
    """, (stock_id, stock_id)))
