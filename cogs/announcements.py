"""Lineup locking, score updates, and announcements in New York local time."""

import datetime
import logging
import os
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks
from sqlalchemy import delete, tuple_, update

from models.scores import WeekStatus
from week_lifecycle import add_week_teams_to_waivers
from week_status_cache import WEEK_STATUS_COLUMNS
from models.transactions import TradeProposal, TradeTeams

logger = logging.getLogger("discord")
NEW_YORK = ZoneInfo("America/New_York")


class Announcements(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.lineup_lock_check.start()
        self.weekend_score_update.start()
        self.final_score_check.start()
        self.finish_week_check.start()
        self.waiver_processing.start()

    def cog_unload(self):
        self.lineup_lock_check.cancel()
        self.weekend_score_update.cancel()
        self.final_score_check.cancel()
        self.finish_week_check.cancel()
        self.waiver_processing.cancel()

    async def send_announcement(self, content):
        raw_channel_id = os.getenv("ANNOUNCEMENTS_CHANNEL_ID")
        if not raw_channel_id:
            logger.warning("Announcement skipped: ANNOUNCEMENTS_CHANNEL_ID is not set.")
            return
        try:
            channel_id = int(raw_channel_id)
            if channel_id <= 0:
                raise ValueError
        except ValueError:
            logger.error("Announcement skipped: ANNOUNCEMENTS_CHANNEL_ID must be a positive integer.")
            return

        try:
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                channel = await self.bot.fetch_channel(channel_id)
            await channel.send(content)
        except (discord.HTTPException, discord.InvalidData, AttributeError):
            # Keep scheduled jobs alive after a Discord delivery failure.
            logger.exception("Could not send the announcement.")

    @tasks.loop(seconds=60)
    async def lineup_lock_check(self):
        try:
            locked_weeks = await self.lock_due_lineups()
            if locked_weeks:
                await self.send_announcement("Fantasy lineups are now locked for the week. The deadline to change your starters has passed.")
        except Exception:
            # Rollback is handled by the transaction; retry on the next check.
            logger.exception("Automatic lineup lock check failed.")

    @lineup_lock_check.before_loop
    async def before_lineup_lock_check(self):
        await self.bot.wait_until_ready()

    async def lock_due_lineups(self, now=None):
        """Atomically lock due active weeks, including deadlines missed offline."""
        if now is None:
            now = datetime.datetime.now(NEW_YORK)
        else:
            now = now.astimezone(NEW_YORK)
        cutoff_date = now.date()
        if now.hour < 16:
            cutoff_date -= datetime.timedelta(days=1)

        cache = self.bot.week_statuses
        async with cache.write_lock:
            due_weeks = [
                (status.year, status.week)
                for status in cache.ordered()
                if status.active and not status.lineups_locked
                and status.week_start_date is not None
                and status.week_start_date <= cutoff_date
            ]
            if not due_weeks:
                return []
            async with self.bot.async_session() as session:
                result = await session.execute(
                    update(WeekStatus)
                    .where(
                        tuple_(WeekStatus.year, WeekStatus.week).in_(due_weeks),
                        WeekStatus.active.is_(True),
                        WeekStatus.lineups_locked.is_(False),
                        WeekStatus.week_start_date <= cutoff_date,
                    )
                    .values(lineups_locked=True)
                    .returning(*WEEK_STATUS_COLUMNS)
                )
                updated_weeks = result.mappings().all()
                locked_weeks = sorted((row["year"], row["week"]) for row in updated_weeks)
                if locked_weeks:
                    for year, week in locked_weeks:
                        await add_week_teams_to_waivers(session, year, week)
                    # Same cleanup as manually running /locklineups.
                    await session.execute(delete(TradeTeams))
                    await session.flush()
                    await session.execute(delete(TradeProposal))
                await cache.commit(session, updated_weeks)
            return locked_weeks

    @tasks.loop(time=datetime.time(hour=22, tzinfo=NEW_YORK))
    async def weekend_score_update(self):
        try:
            await self.run_scheduled_score_updates()
        except Exception:
            logger.exception("Scheduled non-final score update failed.")

    @weekend_score_update.before_loop
    async def before_weekend_score_update(self):
        await self.bot.wait_until_ready()

    async def run_scheduled_score_updates(self, now=None):
        now = datetime.datetime.now(NEW_YORK) if now is None else now.astimezone(NEW_YORK)
        if now.weekday() not in (4, 5):
            return
        weeks = [
            (status.year, status.week)
            for status in self.bot.week_statuses.ordered()
            if status.active and status.lineups_locked and not status.scores_finalized
        ]
        if not weeks:
            return
        admin = self.bot.get_cog("Admin")
        if admin is None:
            logger.error("Scheduled scoring skipped: Admin cog is not loaded.")
            return
        for year, week in weeks:
            try:
                await admin.runScoreUpdate(None, year, week, final=False, states=False)
            except Exception:
                logger.exception("Scheduled scoring failed for %s week %s", year, week)


    @tasks.loop(seconds=60)
    async def final_score_check(self):
        try:
            await self.run_due_final_score_updates()
        except Exception:
            logger.exception("Automatic final score check failed.")

    @final_score_check.before_loop
    async def before_final_score_check(self):
        await self.bot.wait_until_ready()

    async def run_due_final_score_updates(self, now=None):
        now = datetime.datetime.now(NEW_YORK) if now is None else now.astimezone(NEW_YORK)
        cutoff_date = now.date()
        if now.hour < 21:
            cutoff_date -= datetime.timedelta(days=1)
        weeks = [
            (status.year, status.week)
            for status in self.bot.week_statuses.ordered()
            if status.active and not status.scores_finalized
            and status.week_end_date is not None and status.week_end_date <= cutoff_date
        ]
        if not weeks:
            return
        admin = self.bot.get_cog("Admin")
        if admin is None:
            logger.error("Automatic final scoring skipped: Admin cog is not loaded.")
            return
        for year, week in weeks:
            try:
                await admin.runScoreUpdate(None, year, week, final=True, states=False)
            except Exception:
                # Failed scoring remains unfinalized and is retried next minute.
                logger.exception("Automatic final scoring failed for %s week %s", year, week)


    @tasks.loop(seconds=60)
    async def finish_week_check(self):
        try:
            await self.run_due_week_finishes()
        except Exception:
            logger.exception("Automatic finish-week check failed.")

    @finish_week_check.before_loop
    async def before_finish_week_check(self):
        await self.bot.wait_until_ready()

    async def run_due_week_finishes(self, now=None):
        now = datetime.datetime.now(NEW_YORK) if now is None else now.astimezone(NEW_YORK)
        weeks = [
            (status.year, status.week)
            for status in self.bot.week_statuses.ordered()
            if status.active and status.scores_finalized
            and status.week_end_date is not None and status.week_end_date < now.date()
        ]
        if not weeks:
            return
        admin = self.bot.get_cog("Admin")
        if admin is None:
            logger.error("Automatic finish-week skipped: Admin cog is not loaded.")
            return
        for year, week in weeks:
            try:
                finished = await admin.finishWeekTask(year, week, require_finalized=True)
                if finished:
                    await self.send_announcement(f"Deactivated week {week} in {year}")
            except Exception:
                logger.exception("Automatic finish-week failed for %s week %s", year, week)


    @tasks.loop(seconds=60)
    async def waiver_processing(self):
        try:
            await self.run_scheduled_waiver_processing()
        except Exception:
            logger.exception("Scheduled waiver processing failed.")

    @waiver_processing.before_loop
    async def before_waiver_processing(self):
        await self.bot.wait_until_ready()

    async def run_scheduled_waiver_processing(self, now=None):
        now = datetime.datetime.now(NEW_YORK) if now is None else now.astimezone(NEW_YORK)
        if now.weekday() not in (1, 2, 3) or now.hour < 7:
            return
        admin = self.bot.get_cog("Admin")
        if admin is None:
            logger.error("Scheduled waivers skipped: Admin cog is not loaded.")
            return
        processed_field = {
            1: "tuesday_processed",
            2: "wednesday_processed",
            3: "thursday_processed",
        }[now.weekday()]
        await admin.processWaiversTask(
            processed_field=processed_field, scheduled_date=now.date()
        )


async def setup(bot):
    await bot.add_cog(Announcements(bot))
