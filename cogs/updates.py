import discord
from discord import app_commands
from discord.ext import commands

import config
from utils.embeds import build
from utils.embeds import error as error_embed
from utils.embeds import success as success_embed
from utils.logger import log_exception, log_interaction, log_ticket
from utils.permissions import is_staff

STATUS_COLORS = {
    "Rolling Out": 0x5865F2,
    "Under Review": 0xF0B232,
    "Action Required": 0xE67E22,
    "Completed": 0x57F287,
}


class Updates(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    def build_embed(self, author, status, headline, details, expected_time, next_step):
        embed = build(
            headline,
            details,
            color=STATUS_COLORS[status],
            fields=(
                ("Status", status),
                ("Expected", expected_time),
                ("Next Step", next_step, False),
            ),
            footer=f"Update by {author.display_name}",
        )
        if self.bot.user:
            embed.set_author(
                name=config.BOT_NAME, icon_url=self.bot.user.display_avatar.url
            )
        return embed

    async def resolve_panel_channel(self, guild):
        channel_id = config.get_guild_config(guild.id)["TICKET_PANEL_CHANNEL_ID"]
        channel = guild.get_channel(channel_id)
        if channel is None and channel_id:
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.HTTPException as error:
                log_exception(
                    "UPDATE",
                    error,
                    guild=guild,
                    context=f"Configured panel channel {channel_id} is unavailable",
                )
                return None
        return channel if isinstance(channel, discord.TextChannel) else None

    @app_commands.command(
        name="updatez", description="Post a status update in the ticket panel channel"
    )
    @app_commands.describe(
        status="Current stage of the update",
        headline="Short title",
        details="What is changing or being reviewed",
        expected_time="Optional completion time",
        next_step="Optional next step",
    )
    @app_commands.choices(
        status=[app_commands.Choice(name=value, value=value) for value in STATUS_COLORS]
    )
    async def updatez(
        self,
        interaction: discord.Interaction,
        status: app_commands.Choice[str],
        headline: app_commands.Range[str, 3, 100],
        details: app_commands.Range[str, 10, 1000],
        expected_time: app_commands.Range[str, 2, 100] | None = None,
        next_step: app_commands.Range[str, 3, 300] | None = None,
    ):
        if interaction.guild is None or not config.is_guild_configured(
            interaction.guild.id
        ):
            await interaction.response.send_message(
                embed=error_embed("This command only works in a configured server."),
                ephemeral=True,
            )
            return
        if not is_staff(interaction.user):
            await interaction.response.send_message(
                embed=error_embed("Only staff can publish updates."), ephemeral=True
            )
            return
        log_interaction(
            interaction.user, "updatez", interaction.channel, details=status.value
        )
        await interaction.response.defer(ephemeral=True)
        channel = await self.resolve_panel_channel(interaction.guild)
        if channel is None:
            await interaction.followup.send(
                embed=error_embed(
                    "The ticket panel channel is missing. Run `/setup repair` first."
                ),
                ephemeral=True,
            )
            return
        embed = self.build_embed(
            interaction.user, status.value, headline, details, expected_time, next_step
        )
        try:
            message = await channel.send(embed=embed)
        except discord.HTTPException as error:
            reference = log_exception(
                "UPDATE",
                error,
                guild=interaction.guild,
                channel=channel,
                user=interaction.user,
                context="Update publish failed",
            )
            await interaction.followup.send(
                embed=error_embed(
                    f"The update could not be posted. Error reference: `{reference}`"
                ),
                ephemeral=True,
            )
            return
        log_ticket(
            "Update Published",
            channel,
            interaction.user,
            details=f"Status: {status.value}, Message ID: {message.id}",
        )
        await interaction.followup.send(
            embed=success_embed(f"Update posted in {channel.mention}."), ephemeral=True
        )


async def setup(bot):
    await bot.add_cog(Updates(bot))
