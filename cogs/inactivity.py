import time
from datetime import datetime

import aiosqlite
from discord.ext import commands, tasks

import config
from utils import ticket_lifecycle
from utils.embeds import WARNING, build
from utils.logger import log_exception, log_inactivity, log_performance
from utils.members import resolve_member
from utils.ticket_database import (
    get_open_tickets,
    mark_ticket_deleted,
    mark_ticket_warned,
)

AUTO_CLOSE_REASON = "Closed automatically: the ticket owner did not reply."


def hours_since(value, guild_id, now=None):
    if not value:
        return 0.0
    timezone = ticket_lifecycle.guild_timezone(guild_id)
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return 0.0
    if parsed.tzinfo is None:
        parsed = timezone.localize(parsed)
    current = now or datetime.now(timezone)
    return max(0.0, (current - parsed.astimezone(timezone)).total_seconds() / 3600.0)


class Inactivity(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.check_inactivity.add_exception_type(aiosqlite.Error)
        self.check_inactivity.start()

    def cog_unload(self):
        self.check_inactivity.cancel()

    @tasks.loop(minutes=30)
    async def check_inactivity(self):
        started = time.perf_counter()
        for ticket in await get_open_tickets():
            guild = self.bot.get_guild(ticket["guild_id"])
            if guild is None:
                continue
            channel = guild.get_channel(ticket["channel_id"])
            if channel is None:
                await mark_ticket_deleted(ticket["channel_id"])
                log_inactivity(
                    "Missing channel marked deleted",
                    details=f"Guild ID: {guild.id}, Channel ID: {ticket['channel_id']}",
                )
                continue
            if ticket["waiting_on"] != "user":
                continue
            try:
                await self.process_ticket(guild, channel, ticket)
            except Exception as error:
                log_exception(
                    "INACTIVITY",
                    error,
                    guild=guild,
                    channel=channel,
                    context="Inactivity check failed",
                )
        log_performance("worker.inactivity_audit", started, threshold_ms=1500)

    async def process_ticket(self, guild, channel, ticket):
        if ticket["warned_inactive"]:
            if hours_since(ticket["warned_at"], guild.id) >= config.INACTIVITY_CLOSE_HOURS:
                await ticket_lifecycle.close_ticket_channel(
                    channel,
                    self.bot.user,
                    AUTO_CLOSE_REASON,
                    self.bot,
                    expected_warned_at=ticket["warned_at"],
                )
            return
        reference = ticket["waiting_changed_at"] or ticket["created_at"]
        inactive_hours = hours_since(reference, guild.id)
        if inactive_hours < config.INACTIVITY_WARN_HOURS:
            return
        member = await resolve_member(guild, ticket["user_id"])
        mention = member.mention if member else f"<@{ticket['user_id']}>"
        await channel.send(
            content=mention,
            embed=build(
                "Inactivity Reminder",
                (
                    f"This ticket has had no reply for {config.INACTIVITY_WARN_HOURS} hours. "
                    f"It closes automatically in {config.INACTIVITY_CLOSE_HOURS} hours unless you reply."
                ),
                color=WARNING,
                footer="Ticket",
            ),
        )
        await mark_ticket_warned(channel.id, ticket_lifecycle.now_iso(guild.id))
        log_inactivity(
            "Issued inactivity warning",
            channel,
            member,
            details=f"Inactive hours: {inactive_hours:.1f}",
        )

    @check_inactivity.before_loop
    async def before_check_inactivity(self):
        await self.bot.wait_until_ready()

    @check_inactivity.error
    async def check_inactivity_error(self, error):
        log_exception("INACTIVITY", error, context="Inactivity background worker stopped")


async def setup(bot):
    await bot.add_cog(Inactivity(bot))
