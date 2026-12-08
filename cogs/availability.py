import asyncio

import discord
import pytz
from discord import app_commands
from discord.ext import commands

import config
from utils import ticket_lifecycle
from utils.embeds import build, estimate_response_time, ticket_panel
from utils.embeds import error as error_embed
from utils.logger import log_exception, log_interaction
from utils.members import is_online
from utils.permissions import is_staff
from utils.ticket_database import (
    get_staff_availability,
    get_ticket_panels,
    register_ticket_panel,
    remove_ticket_panel,
    set_staff_availability,
)

STATUS_CHOICES = ["Available", "Busy", "Away", "On Break", "Do Not Assign", "Offline"]
STATUS_COLORS = {
    "Available": 0x57F287,
    "Busy": 0xF0B232,
    "Away": 0xE67E22,
    "On Break": 0x3498DB,
    "Do Not Assign": 0xED4245,
    "Offline": 0x747F8D,
}


def is_ticket_panel_message(bot, message):
    if not bot.user or message.author.id != bot.user.id:
        return False
    return any(
        getattr(component, "custom_id", None) == "zer_application_dropdown"
        for row in message.components
        for component in getattr(row, "children", [])
    )


def count_available(guild, records):
    return sum(
        1
        for record in records
        if record["status"] == "Available"
        and (member := guild.get_member(record["user_id"])) is not None
        and is_staff(member)
        and is_online(member)
    )


async def require_staff(interaction):
    if interaction.guild is None or not config.is_guild_configured(interaction.guild.id):
        await interaction.response.send_message(
            embed=error_embed("This command only works in a configured server."),
            ephemeral=True,
        )
        return False
    if not is_staff(interaction.user):
        await interaction.response.send_message(
            embed=error_embed("Only staff can use this command."), ephemeral=True
        )
        return False
    return True


class Availability(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.presence_refresh_tasks = {}
        self.panel_state = {}

    def cog_unload(self):
        for task in self.presence_refresh_tasks.values():
            task.cancel()

    async def delayed_presence_refresh(self, guild):
        try:
            await asyncio.sleep(10)
            await self.refresh_ticket_panels(guild)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log_exception(
                "AVAILABILITY",
                error,
                guild=guild,
                context="Presence-based ticket panel refresh failed",
            )
        finally:
            self.presence_refresh_tasks.pop(guild.id, None)

    @commands.Cog.listener()
    async def on_presence_update(self, before, after):
        if before.status == after.status or after.bot or not is_staff(after):
            return
        if not config.is_guild_configured(after.guild.id):
            return
        if is_online(before) == is_online(after):
            return
        current = self.presence_refresh_tasks.get(after.guild.id)
        if current is None or current.done():
            self.presence_refresh_tasks[after.guild.id] = asyncio.create_task(
                self.delayed_presence_refresh(after.guild)
            )

    async def discover_ticket_panels(self, guild):
        channel = guild.get_channel(config.get_guild_config(guild.id)["TICKET_PANEL_CHANNEL_ID"])
        if channel is None:
            return
        timezone = pytz.timezone(config.get_timezone(guild.id))
        try:
            async for message in channel.history(limit=100):
                if is_ticket_panel_message(self.bot, message):
                    await register_ticket_panel(
                        guild.id,
                        channel.id,
                        message.id,
                        message.created_at.astimezone(timezone).isoformat(),
                    )
        except discord.HTTPException as error:
            log_exception(
                "AVAILABILITY",
                error,
                guild=guild,
                channel=channel,
                context="Ticket panel discovery failed",
            )

    async def refresh_ticket_panels(self, guild, force=False):
        records = await get_staff_availability(guild.id)
        available_staff = count_available(guild, records)
        response_time = estimate_response_time(available_staff)
        if not force and self.panel_state.get(guild.id) == available_staff:
            return 0, available_staff, response_time
        panels = await get_ticket_panels(guild.id)
        if not panels:
            await self.discover_ticket_panels(guild)
            panels = await get_ticket_panels(guild.id)
        refreshed = 0
        for panel in panels:
            channel = guild.get_channel(panel["channel_id"])
            if channel is None:
                await remove_ticket_panel(guild.id, panel["message_id"])
                continue
            try:
                message = await channel.fetch_message(panel["message_id"])
                await message.edit(
                    embed=ticket_panel(
                        self.bot,
                        guild=guild,
                        available_staff=available_staff,
                        response_time=response_time,
                    )
                )
                refreshed += 1
            except discord.NotFound:
                await remove_ticket_panel(guild.id, panel["message_id"])
            except discord.HTTPException as error:
                log_exception(
                    "AVAILABILITY",
                    error,
                    guild=guild,
                    channel=channel,
                    context="Ticket panel refresh failed",
                )
        self.panel_state[guild.id] = available_staff
        return refreshed, available_staff, response_time

    @app_commands.command(
        name="availability", description="Set your availability for ticket work"
    )
    @app_commands.describe(status="Your current availability")
    @app_commands.choices(
        status=[app_commands.Choice(name=value, value=value) for value in STATUS_CHOICES]
    )
    async def availability(
        self, interaction: discord.Interaction, status: app_commands.Choice[str]
    ):
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        await set_staff_availability(
            interaction.guild.id,
            interaction.user.id,
            status.value,
            ticket_lifecycle.now_iso(interaction.guild.id),
        )
        refreshed, available_staff, response_time = await self.refresh_ticket_panels(
            interaction.guild, force=True
        )
        log_interaction(
            interaction.user,
            "availability",
            interaction.channel,
            details=f"Status: {status.value}, Panels refreshed: {refreshed}",
        )
        await interaction.followup.send(
            embed=build(
                "Availability Updated",
                f"Your status is now **{status.value}**.",
                color=STATUS_COLORS[status.value],
                fields=(
                    ("Staff Available", str(available_staff)),
                    ("Response Time", response_time),
                ),
                footer="Staff",
                timestamp=False,
            ),
            ephemeral=True,
        )

    @app_commands.command(
        name="availabilitylist", description="Show the availability of the staff team"
    )
    async def availabilitylist(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        guild = interaction.guild
        records = [
            (member, record)
            for record in await get_staff_availability(guild.id)
            if (member := guild.get_member(record["user_id"])) is not None
            and is_staff(member)
        ]
        available_staff = count_available(guild, [record for _, record in records])
        lines = []
        for member, record in records:
            status = record["status"]
            if status == "Available" and not is_online(member):
                status = "Available (offline on Discord)"
            lines.append(f"{member.mention}: **{status}**")
        await interaction.response.send_message(
            embed=build(
                "Staff Availability",
                "\n".join(lines)[:4000] or "No staff member has set a status yet.",
                fields=(
                    ("Staff Available", str(available_staff)),
                    ("Response Time", estimate_response_time(available_staff)),
                ),
                footer="Staff",
                timestamp=False,
            ),
            ephemeral=True,
        )


async def setup(bot):
    await bot.add_cog(Availability(bot))
