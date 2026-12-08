import time
from datetime import datetime

import aiosqlite
import discord
from discord.ext import commands, tasks

import config
from utils import ticket_lifecycle
from utils.embeds import DANGER, WARNING, build
from utils.logger import log_exception, log_performance, log_ticket
from utils.members import is_online
from utils.permissions import is_staff
from utils.ticket_database import (
    get_open_tickets,
    register_escalation_event,
    remove_escalation_event,
)


def minutes_since(value, guild_id, now=None):
    if not value:
        return 0.0
    timezone = ticket_lifecycle.guild_timezone(guild_id)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = timezone.localize(parsed)
    current = now or datetime.now(timezone)
    return max(0.0, (current - parsed.astimezone(timezone)).total_seconds() / 60.0)


def staff_coverage(guild):
    guild_config = config.get_guild_config(guild.id)
    role_ids = set(guild_config["OWNER_ROLES"]) | {
        guild_config["MOD_ROLE"],
        guild_config["TRIAL_MOD_ROLE"],
    }
    roles = [guild.get_role(role_id) for role_id in role_ids]
    online = [
        member
        for member in guild.members
        if not member.bot and is_staff(member) and is_online(member)
    ]
    return {
        "online": len(online),
        "roles": " ".join(role.mention for role in roles if role is not None),
    }


class Escalations(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.audit_escalations.change_interval(minutes=config.ESCALATION_SCAN_MINUTES)
        self.audit_escalations.add_exception_type(aiosqlite.Error)
        self.audit_escalations.start()

    def cog_unload(self):
        self.audit_escalations.cancel()

    async def send_escalation(
        self,
        channel,
        coverage,
        event_key,
        title,
        description,
        critical,
        user_id=None,
        mention_roles=False,
    ):
        guild = channel.guild
        registered = await register_escalation_event(
            guild.id, channel.id, event_key, ticket_lifecycle.now_iso(guild.id)
        )
        if not registered:
            return False
        role_mentions = coverage["roles"] if mention_roles or not coverage["online"] else ""
        user_mention = f"<@{user_id}>" if user_id else ""
        content = " ".join(value for value in (user_mention, role_mentions) if value)
        embed = build(
            title,
            description,
            color=DANGER if critical else WARNING,
            fields=(
                ("Severity", "Critical" if critical else "High"),
                ("Staff Online", str(coverage["online"])),
            ),
            footer="Escalation",
        )
        try:
            await channel.send(
                content=content or None,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(
                    roles=bool(role_mentions), users=bool(user_mention), everyone=False
                ),
            )
        except discord.HTTPException:
            await remove_escalation_event(guild.id, channel.id, event_key)
            raise
        log_ticket(
            title,
            channel,
            details=f"Event: {event_key}, Online staff: {coverage['online']}",
        )
        return True

    async def check_ticket(self, channel, ticket, coverage):
        reference = ticket["waiting_changed_at"] or ticket["created_at"]
        response_cycle = str(reference).replace(":", "-")
        if str(ticket["priority"]).lower() == "high":
            await self.send_escalation(
                channel,
                coverage,
                "high_priority",
                "High Priority Ticket",
                "This ticket is marked as high priority and needs prompt attention.",
                critical=True,
            )
        if ticket["waiting_on"] != "staff":
            return
        waiting_minutes = minutes_since(reference, channel.guild.id)
        review_after = config.TICKET_REVIEW_ESCALATION_HOURS * 60
        overdue_after = config.NO_RESPONSE_ESCALATION_HOURS * 60
        if review_after <= waiting_minutes < overdue_after:
            await self.send_escalation(
                channel,
                coverage,
                f"six_hour_ticket_review:{response_cycle}",
                "Ticket Needs Review",
                f"No staff reply for {config.TICKET_REVIEW_ESCALATION_HOURS} hours. Please claim and answer this ticket.",
                critical=False,
            )
        elif waiting_minutes >= overdue_after:
            await self.send_escalation(
                channel,
                coverage,
                f"no_response_24h:{response_cycle}",
                "Ticket Overdue",
                f"No staff reply for {config.NO_RESPONSE_ESCALATION_HOURS} hours. The staff roles have been notified.",
                critical=True,
                user_id=ticket["user_id"],
                mention_roles=True,
            )

    @tasks.loop(minutes=5)
    async def audit_escalations(self):
        started = time.perf_counter()
        tickets_by_guild = {}
        for ticket in await get_open_tickets():
            tickets_by_guild.setdefault(ticket["guild_id"], []).append(ticket)
        for guild_id, tickets in tickets_by_guild.items():
            guild = self.bot.get_guild(guild_id)
            if guild is None or not config.is_guild_configured(guild_id):
                continue
            coverage = staff_coverage(guild)
            for ticket in tickets:
                channel = guild.get_channel(ticket["channel_id"])
                if channel is None:
                    continue
                try:
                    await self.check_ticket(channel, ticket, coverage)
                except Exception as error:
                    log_exception(
                        "ESCALATION",
                        error,
                        guild=guild,
                        channel=channel,
                        context="Ticket escalation check failed",
                    )
        log_performance("worker.escalation_audit", started, threshold_ms=1500)

    @audit_escalations.before_loop
    async def before_audit_escalations(self):
        await self.bot.wait_until_ready()

    @audit_escalations.error
    async def audit_escalations_error(self, error):
        log_exception("ESCALATION", error, context="Escalation background worker stopped")


async def setup(bot):
    await bot.add_cog(Escalations(bot))
