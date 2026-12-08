import discord
from discord import app_commands
from discord.ext import commands

import config
from utils.embeds import error as error_embed
from utils.governance import approval_queued_embed, queue_moderation_approval
from utils.logger import log_command, log_exception
from utils.members import resolve_banned_user, resolve_user
from utils.moderation import MAX_TIMEOUT_SECONDS, case_embed, perform_action
from utils.permissions import can_ban, can_kick, can_moderate_target, is_staff
from views.moderation_confirm import ModerationConfirm, confirm_embed

UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}
UNIT_NAMES = {"s": "seconds", "m": "minutes", "h": "hours"}
CONFIRMABLE = {
    "BAN": (can_ban, resolve_user),
    "UNBAN": (can_ban, resolve_banned_user),
    "KICK": (can_kick, resolve_user),
}


class Moderation(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def reject(self, interaction, message):
        embed = error_embed(message)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    async def confirm(self, interaction, action, user_input, reason):
        log_command(
            interaction.user,
            f"/{action.lower()}z",
            interaction.channel,
            f"user={user_input}, reason={reason}",
        )
        guild = interaction.guild
        if guild is None or not config.is_guild_configured(guild.id):
            await self.reject(interaction, "This command only works in a configured server.")
            return
        permission, resolver = CONFIRMABLE[action]
        if not permission(interaction.user):
            await self.reject(interaction, "You do not have permission to use this command.")
            return
        target, target_name, target_id = await resolver(guild, self.bot, user_input)
        if not target and not target_id:
            await self.reject(interaction, f"No user matches `{user_input}`.")
            return
        await interaction.response.send_message(
            embed=confirm_embed(action, target_name, reason),
            view=ModerationConfirm(
                action, interaction.user.id, target or target_id, target_name, reason
            ),
        )

    @app_commands.command(name="banz", description="Ban a user after confirmation")
    @app_commands.describe(user="Username, mention or user ID", reason="Reason for the ban")
    async def banz(
        self,
        interaction: discord.Interaction,
        user: app_commands.Range[str, 1, 100],
        reason: app_commands.Range[str, 1, 400] | None = None,
    ):
        await self.confirm(interaction, "BAN", user, reason)

    @app_commands.command(name="unbanz", description="Unban a user after confirmation")
    @app_commands.describe(user="Username, mention or user ID", reason="Reason for the unban")
    async def unbanz(
        self,
        interaction: discord.Interaction,
        user: app_commands.Range[str, 1, 100],
        reason: app_commands.Range[str, 1, 400] | None = None,
    ):
        await self.confirm(interaction, "UNBAN", user, reason)

    @app_commands.command(name="kickz", description="Kick a member after confirmation")
    @app_commands.describe(user="Username, mention or user ID", reason="Reason for the kick")
    async def kickz(
        self,
        interaction: discord.Interaction,
        user: app_commands.Range[str, 1, 100],
        reason: app_commands.Range[str, 1, 400] | None = None,
    ):
        await self.confirm(interaction, "KICK", user, reason)

    @app_commands.command(name="mutez", description="Time out a member")
    @app_commands.describe(
        user="Member to time out",
        time="Length of the timeout",
        unit="Seconds, minutes or hours",
        reason="Reason for the timeout",
    )
    @app_commands.choices(
        unit=[
            app_commands.Choice(name="Seconds", value="s"),
            app_commands.Choice(name="Minutes", value="m"),
            app_commands.Choice(name="Hours", value="h"),
        ]
    )
    async def mutez(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        time: app_commands.Range[int, 1, MAX_TIMEOUT_SECONDS],
        unit: app_commands.Choice[str],
        reason: app_commands.Range[str, 3, 300] | None = None,
    ):
        guild = interaction.guild
        log_command(
            interaction.user,
            "/mutez",
            interaction.channel,
            f"user={user.id}, time={time}{unit.value}, reason={reason}",
        )
        if guild is None or not config.is_guild_configured(guild.id):
            await self.reject(interaction, "This command only works in a configured server.")
            return
        if not is_staff(interaction.user):
            await self.reject(interaction, "You do not have permission to time out members.")
            return
        seconds = time * UNIT_SECONDS[unit.value]
        if seconds > MAX_TIMEOUT_SECONDS:
            await self.reject(interaction, "Timeouts cannot be longer than 28 days.")
            return
        if user.bot:
            await self.reject(interaction, "Bots cannot be timed out.")
            return
        if not can_moderate_target(interaction.user, user):
            await self.reject(
                interaction,
                "You cannot moderate yourself, the server owner or a member with an equal or higher role.",
            )
            return
        if guild.me is None or not guild.me.guild_permissions.moderate_members:
            await self.reject(interaction, "I need the Moderate Members permission.")
            return
        if user.top_role >= guild.me.top_role:
            await self.reject(interaction, "My highest role must be above the member's highest role.")
            return
        reason_text = reason or "No reason given"
        duration_text = f"{time} {UNIT_NAMES[unit.value]}"
        await interaction.response.defer(ephemeral=True)
        try:
            approval = await queue_moderation_approval(
                self.bot,
                guild,
                interaction.user,
                "TIMEOUT",
                user.id,
                user.display_name,
                reason_text,
                {"duration_seconds": seconds, "duration_text": duration_text},
            )
        except RuntimeError as error:
            await self.reject(interaction, str(error))
            return
        if approval:
            await interaction.followup.send(embed=approval_queued_embed(approval), ephemeral=True)
            return
        try:
            uuid, dm_sent = await perform_action(
                guild,
                interaction.user,
                "TIMEOUT",
                user,
                user.display_name,
                reason_text,
                duration_seconds=seconds,
                duration_text=duration_text,
            )
        except discord.HTTPException as error:
            reference = log_exception(
                "MODERATION",
                error,
                guild=guild,
                channel=interaction.channel,
                user=interaction.user,
                context=f"Timeout rejected for target {user.id}",
            )
            await self.reject(
                interaction,
                f"Discord rejected the timeout. Error reference: `{reference}`",
            )
            return
        await interaction.followup.send(
            embed=case_embed(
                "TIMEOUT",
                user,
                user.display_name,
                interaction.user,
                reason_text,
                uuid,
                dm_sent=dm_sent,
                duration=duration_text,
            ),
            ephemeral=True,
        )


async def setup(bot):
    await bot.add_cog(Moderation(bot))
