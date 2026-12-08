import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from utils import ticket_lifecycle
from utils.embeds import (
    PRIMARY,
    SUCCESS,
    WARNING,
    apply_ticket_label,
    build,
    ticket_claimed_dm,
)
from utils.embeds import error as error_embed
from utils.logger import log_exception, log_interaction, log_ticket
from utils.permissions import is_staff
from utils.ticket_database import (
    get_ticket_controls,
    get_ticket_record,
    mark_ticket_deleted,
    process_ticket_message,
    set_ticket_control_message,
    set_ticket_label,
    set_ticket_waiting_on,
    transfer_ticket_claim,
)
from views.dropdown import TicketPanel
from views.ticket_buttons import ClosedTicketButtons, TicketButtons

CONTROL_IDS = {"open": "zer_claim", "closed": "zer_reopen"}
NEGATIVE_CACHE_LIMIT = 5000
TRANSFER_ERRORS = {
    "unclaimed": "This ticket is unclaimed. Claim it before transferring it.",
    "same": "This ticket is already assigned to that staff member.",
    "not_found": "This channel is not an open ticket.",
    "not_open": "This channel is not an open ticket.",
}


def component_ids(message):
    return {
        getattr(component, "custom_id", None)
        for row in message.components
        for component in getattr(row, "children", [])
    }


async def require_ticket_staff(interaction):
    if not is_staff(interaction.user):
        await interaction.response.send_message(
            embed=error_embed("Only staff can use this command."), ephemeral=True
        )
        return False
    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message(
            embed=error_embed("Use this command inside a ticket channel."),
            ephemeral=True,
        )
        return False
    return True


class Tickets(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.recovered = False
        self.non_ticket_channels = set()

    async def find_control_message(self, channel, record):
        wanted = CONTROL_IDS["closed" if record.get("status") == "closed" else "open"]
        async for candidate in channel.history(
            limit=100, oldest_first=record.get("status") == "open"
        ):
            if candidate.author.id != self.bot.user.id:
                continue
            if wanted in component_ids(candidate):
                await set_ticket_control_message(channel.id, candidate.id)
                return candidate
        return None

    async def control_message(self, channel, record):
        if record.get("control_message_id"):
            try:
                return await channel.fetch_message(record["control_message_id"])
            except discord.HTTPException as error:
                log_ticket(
                    "Stored Ticket Controls Unavailable",
                    channel,
                    details=f"{type(error).__name__}, searching the channel history",
                )
        try:
            return await self.find_control_message(channel, record)
        except discord.HTTPException as error:
            log_exception(
                "TICKET",
                error,
                guild=channel.guild,
                channel=channel,
                context="Ticket control message lookup failed",
            )
            return None

    async def recover_waiting_state(self, channel, record):
        waiting_on = "staff"
        changed_at = discord.utils.utcnow().isoformat()
        try:
            async for candidate in channel.history(limit=250):
                if candidate.author.bot:
                    continue
                if candidate.author.id == record.get("user_id"):
                    changed_at = candidate.created_at.isoformat()
                    break
                if is_staff(candidate.author):
                    waiting_on = "user"
                    changed_at = candidate.created_at.isoformat()
                    break
        except discord.HTTPException as error:
            log_exception(
                "TICKET",
                error,
                guild=channel.guild,
                channel=channel,
                context="Legacy ticket response state recovery failed",
            )
        await set_ticket_waiting_on(channel.id, waiting_on, changed_at)

    async def recover_controls(self, channel, record):
        message_id = record.get("control_message_id")
        if message_id:
            await asyncio.sleep(0.25)
            try:
                await channel.fetch_message(message_id)
                return
            except discord.NotFound:
                log_ticket(
                    "Stored Ticket Controls Missing",
                    channel,
                    details=f"Recreating controls for message {message_id}",
                )
            except discord.HTTPException as error:
                log_exception(
                    "TICKET",
                    error,
                    guild=channel.guild,
                    channel=channel,
                    context="Stored ticket control verification failed",
                )
                return
        try:
            if await self.find_control_message(channel, record) is not None:
                return
            closed = record.get("status") == "closed"
            embed = build(
                "Ticket Controls",
                "The controls for this ticket were restored.",
                color=WARNING if closed else PRIMARY,
                footer="Ticket",
            )
            if not closed:
                apply_ticket_label(embed, record.get("label"))
            message = await channel.send(
                embed=embed, view=ticket_lifecycle.controls_for(record)
            )
            await set_ticket_control_message(channel.id, message.id)
            log_ticket(
                "Missing Ticket Controls Recreated",
                channel,
                details=f"Status: {record.get('status')}",
            )
        except Exception as error:
            log_exception(
                "TICKET",
                error,
                guild=channel.guild,
                channel=channel,
                context="Ticket control recovery failed",
            )

    @commands.Cog.listener()
    async def on_ready(self):
        if self.recovered:
            return
        self.recovered = True
        after_id = 0
        while True:
            records = await get_ticket_controls(after_id=after_id, limit=500)
            if not records:
                break
            for record in records:
                after_id = record["id"]
                channel = self.bot.get_channel(record["channel_id"])
                if not isinstance(channel, discord.TextChannel):
                    if self.bot.get_guild(record.get("guild_id")) is not None:
                        await mark_ticket_deleted(record["channel_id"])
                        log_ticket(
                            "Missing Ticket Channel Reconciled",
                            record["channel_id"],
                            details=f"Guild ID: {record.get('guild_id')}",
                        )
                    continue
                if (
                    record.get("status") == "open"
                    and "waiting_changed_at" in record
                    and not record["waiting_changed_at"]
                ):
                    await self.recover_waiting_state(channel, record)
                await self.recover_controls(channel, record)

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or message.guild is None:
            return
        if not isinstance(message.channel, discord.TextChannel):
            return
        channel_id = message.channel.id
        if channel_id in self.non_ticket_channels:
            return
        ticket = await get_ticket_record(channel_id)
        if ticket is None:
            if "ticket_owner:" not in (message.channel.topic or ""):
                if len(self.non_ticket_channels) >= NEGATIVE_CACHE_LIMIT:
                    self.non_ticket_channels.clear()
                self.non_ticket_channels.add(channel_id)
            return
        if ticket["status"] != "open":
            return
        staff_message = is_staff(message.author)
        if message.author.id != ticket["user_id"] and not staff_message:
            return
        result = await process_ticket_message(
            channel_id,
            message.author.id,
            staff_message,
            discord.utils.utcnow().isoformat(),
        )
        if not result.get("auto_claimed"):
            return
        ticket["claimed_by"] = message.author.id
        await ticket_lifecycle.sync_controls(message.channel, ticket)
        await ticket_lifecycle.announce_claim(
            message.channel,
            ticket["user_id"],
            message.author,
            self.bot,
            f"{message.author.mention} replied first and now handles this ticket.",
        )

    @app_commands.command(
        name="waitingz", description="Set who needs to reply next in this ticket"
    )
    @app_commands.describe(state="Who is expected to reply next")
    @app_commands.choices(
        state=[
            app_commands.Choice(name="Waiting for User", value="user"),
            app_commands.Choice(name="Waiting for Staff", value="staff"),
        ]
    )
    async def waitingz(
        self, interaction: discord.Interaction, state: app_commands.Choice[str]
    ):
        if not await require_ticket_staff(interaction):
            return
        updated = await set_ticket_waiting_on(
            interaction.channel.id, state.value, discord.utils.utcnow().isoformat()
        )
        if not updated:
            await interaction.response.send_message(
                embed=error_embed("This channel is not an open ticket."),
                ephemeral=True,
            )
            return
        log_interaction(
            interaction.user, "waitingz", interaction.channel, details=state.value
        )
        if state.value == "user":
            description = (
                f"{interaction.user.mention} marked this ticket as waiting for the user. "
                "Inactivity reminders start after 24 hours without a reply."
            )
        else:
            description = (
                f"{interaction.user.mention} marked this ticket as waiting for staff."
            )
        await interaction.response.send_message(
            embed=build(state.name, description, footer="Ticket")
        )

    @app_commands.command(
        name="transferz", description="Hand a claimed ticket to another staff member"
    )
    @app_commands.describe(member="Staff member who should take over this ticket")
    async def transferz(self, interaction: discord.Interaction, member: discord.Member):
        if not await require_ticket_staff(interaction):
            return
        if not is_staff(member):
            await interaction.response.send_message(
                embed=error_embed(f"{member.mention} is not a staff member."),
                ephemeral=True,
            )
            return
        channel = interaction.channel
        result = await transfer_ticket_claim(
            channel.id,
            interaction.user.id,
            member.id,
            discord.utils.utcnow().isoformat(),
        )
        if result["status"] != "transferred":
            await interaction.response.send_message(
                embed=error_embed(TRANSFER_ERRORS[result["status"]]), ephemeral=True
            )
            return
        previous_id = result["previous_claimed_by"]
        await interaction.response.send_message(
            embed=build(
                "Ticket Transferred",
                f"<@{previous_id}> handed this ticket to {member.mention}.",
                color=SUCCESS,
                footer="Ticket",
            )
        )
        ticket = await get_ticket_record(channel.id)
        if ticket:
            await ticket_lifecycle.sync_controls(channel, ticket)
            await ticket_lifecycle.notify_owner(
                channel,
                ticket["user_id"],
                ticket_claimed_dm(interaction.guild, channel, member, self.bot.user),
                "Ticket transferred",
            )
        log_ticket(
            "Transferred",
            channel,
            interaction.user,
            details=f"Previous: {previous_id}, New: {member.id}",
        )

    @app_commands.command(name="labelz", description="Set the label of this ticket")
    @app_commands.describe(label="Label shown on the ticket panel")
    @app_commands.choices(
        label=[
            app_commands.Choice(name="Billing", value="Billing"),
            app_commands.Choice(name="Technical", value="Technical"),
            app_commands.Choice(name="Urgent", value="Urgent"),
            app_commands.Choice(name="Waiting for Customer", value="Waiting for Customer"),
            app_commands.Choice(name="Escalated", value="Escalated"),
            app_commands.Choice(name="Clear Label", value="__clear__"),
        ]
    )
    async def labelz(
        self, interaction: discord.Interaction, label: app_commands.Choice[str]
    ):
        if not await require_ticket_staff(interaction):
            return
        channel = interaction.channel
        ticket = await get_ticket_record(channel.id)
        if (
            ticket is None
            or ticket["guild_id"] != interaction.guild_id
            or ticket["status"] != "open"
        ):
            await interaction.response.send_message(
                embed=error_embed("This channel is not an open ticket."),
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        selected = None if label.value == "__clear__" else label.value
        if not await set_ticket_label(channel.id, selected):
            await interaction.followup.send(
                embed=error_embed("This ticket is no longer open."), ephemeral=True
            )
            return
        synchronized = False
        control = await self.control_message(channel, ticket)
        if control is not None and control.embeds:
            embed = control.embeds[0]
            apply_ticket_label(embed, selected)
            try:
                await control.edit(embed=embed)
                synchronized = True
            except discord.HTTPException as error:
                log_exception(
                    "TICKET",
                    error,
                    guild=interaction.guild,
                    channel=channel,
                    user=interaction.user,
                    context="Ticket label panel update failed",
                )
        log_interaction(
            interaction.user, "labelz", channel, details=f"Label: {selected or 'Cleared'}"
        )
        log_ticket(
            "Label Updated",
            channel,
            interaction.user,
            details=f"Label: {selected or 'Not assigned'}",
        )
        description = f"{interaction.user.mention} set the label to **{selected or 'none'}**."
        if not synchronized:
            description += "\nThe label was saved, but the ticket panel could not be updated."
        await interaction.followup.send(
            embed=build("Label Updated", description, footer="Ticket")
        )


async def setup(bot):
    bot.add_view(TicketPanel())
    bot.add_view(TicketButtons())
    bot.add_view(ClosedTicketButtons())
    await bot.add_cog(Tickets(bot))
