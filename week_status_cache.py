"""Bot-local week status snapshots, published after database commits."""

import asyncio

from sqlalchemy import select

from models.scores import WeekStatus

WEEK_STATUS_COLUMNS = tuple(WeekStatus.__table__.columns)


class WeekStatusCache:
    def __init__(self):
        self._weeks = {}
        self.write_lock = asyncio.Lock()

    async def load(self, session):
        result = await session.execute(select(*WEEK_STATUS_COLUMNS))
        rows = result.mappings().all()
        self._weeks.clear()
        self._store(rows)

    def get(self, year, week):
        return self._weeks.get((year, week))

    def ordered(self):
        return tuple(self._weeks[key] for key in sorted(self._weeks))

    async def commit(self, session, rows, *, replace_year=None):
        """Commit under write_lock before publishing replacement snapshots."""
        await session.commit()
        self._store(rows, replace_year=replace_year)

    def _store(self, rows, *, replace_year=None):
        if replace_year is not None:
            self._weeks = {
                key: status for key, status in self._weeks.items()
                if key[0] != replace_year
            }
        for row in rows:
            status = WeekStatus(**row)
            self._weeks[status.year, status.week] = status
