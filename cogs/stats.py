import discord
from discord import app_commands
from discord.ext import commands

import config
from utils.embeds import build, duration
from utils.embeds import error as error_embed
from utils.logger import log_exception, log_interaction
from utils.permissions import is_staff
from utils.ticket_database import get_leaderboard, get_staff_metrics


async def require_staff(interaction):
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            embed=error_embed("This command only works inside a server."),
            ephemeral=True,
        )
        return False
    if not config.is_guild_configured(interaction.guild.id):
        await interaction.response.send_message(
            embed=error_embed("Run `/setup start` before using ticket statistics."),
            ephemeral=True,
        )
        return False
    if not is_staff(interaction.user):
        await interaction.response.send_message(
            embed=error_embed("Only staff can view statistics."), ephemeral=True
        )
        return False
    return True


def ranking(guild, rows):
    lines = []
    for position, (user_id, count) in enumerate(rows, 1):
        member = guild.get_member(user_id)
        name = member.mention if member else f"<@{user_id}>"
        lines.append(f"**{position}.** {name}: {count}")
    return "\n".join(lines) or "No data yet."


class Stats(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(
        name="stats", description="Show the ticket statistics of one staff member"
    )
    @app_commands.describe(member="Staff member to inspect, or leave empty for yourself")
    async def stats(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ):
        if not await require_staff(interaction):
            return
        target = member or interaction.user
        if not is_staff(target):
            await interaction.response.send_message(
                embed=error_embed(f"{target.mention} is not a staff member."),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        log_interaction(
            interaction.user, "stats", interaction.channel, details=f"Target: {target.id}"
        )
        try:
            metrics = await get_staff_metrics(interaction.guild.id, target.id)
        except Exception as error:
            reference = log_exception(
                "DATABASE",
                error,
                guild=interaction.guild,
                channel=interaction.channel,
                user=interaction.user,
                context=f"Staff statistics lookup failed for {target.id}",
            )
            await interaction.followup.send(
                embed=error_embed(
                    f"Statistics could not be loaded. Error reference: `{reference}`"
                ),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=build(
                "Staff Statistics",
                f"Ticket work of {target.mention} in this server.",
                fields=(
                    ("Open Tickets", str(metrics["open"])),
                    ("Tickets Assigned", str(metrics["assigned"])),
                    ("Tickets Closed", str(metrics["closed"])),
                    ("Time to Claim", duration(metrics["average_claim_seconds"])),
                    ("Time to Resolve", duration(metrics["average_resolution_seconds"])),
                ),
                footer="Statistics",
                thumbnail=target.display_avatar.url,
            ),
            ephemeral=True,
        )

    @app_commands.command(
        name="leaderboard", description="Rank staff members by ticket work"
    )
    async def leaderboard(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        log_interaction(interaction.user, "leaderboard", interaction.channel)
        try:
            board = await get_leaderboard(interaction.guild.id)
        except Exception as error:
            reference = log_exception(
                "DATABASE",
                error,
                guild=interaction.guild,
                channel=interaction.channel,
                user=interaction.user,
                context="Staff leaderboard lookup failed",
            )
            await interaction.followup.send(
                embed=error_embed(
                    f"The leaderboard could not be loaded. Error reference: `{reference}`"
                ),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=build(
                "Staff Leaderboard",
                None,
                color=discord.Color.gold(),
                fields=(
                    ("Tickets Assigned", ranking(interaction.guild, board["assignments"]), False),
                    ("Tickets Closed", ranking(interaction.guild, board["closures"]), False),
                ),
                footer="Statistics",
            ),
            ephemeral=True,
        )


async def setup(bot):
    await bot.add_cog(Stats(bot))
