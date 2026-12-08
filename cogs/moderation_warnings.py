import re

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from utils.database import (
    add_infraction,
    flush_user_activity,
    get_infraction_by_uuid,
    remove_user_warning,
)
from utils.embeds import SUCCESS, build, member_notice
from utils.embeds import error as error_embed
from utils.governance import approval_queued_embed, queue_moderation_approval
from utils.logger import log_command, log_exception, log_filter, log_mod
from utils.members import resolve_user, send_dm
from utils.moderation import case_embed, perform_action
from utils.permissions import can_moderate_target, can_warn_or_view_history

BAD_WORD_PATTERN = (
    re.compile(
        r"\b(" + "|".join(re.escape(word) for word in config.BAD_WORDS) + r")\b",
        re.IGNORECASE,
    )
    if config.BAD_WORDS
    else None
)


def looks_like_case_id(value):
    text = str(value or "").strip()
    return "-" in text or (text.isdigit() and len(text) < 15)


class ModerationWarnings(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.activity = {}
        self.flush_activity.start()

    async def cog_unload(self):
        self.flush_activity.cancel()
        await self.flush()

    async def flush(self):
        pending, self.activity = self.activity, {}
        if not pending:
            return
        try:
            await flush_user_activity(pending)
        except Exception as error:
            log_exception("DATABASE", error, context="Message activity flush failed")

    @tasks.loop(seconds=30)
    async def flush_activity(self):
        await self.flush()

    @flush_activity.before_loop
    async def before_flush_activity(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        matches = BAD_WORD_PATTERN.findall(message.content) if BAD_WORD_PATTERN else []
        counts = self.activity.setdefault(
            (message.guild.id, message.author.id), {"messages": 0, "bad_words": 0}
        )
        counts["messages"] += 1
        if not matches:
            return
        counts["bad_words"] += 1
        words = sorted({match.lower() for match in matches})
        log_filter(message.author, words, message.channel)
        await add_infraction(
            user_id=message.author.id,
            moderator_id=self.bot.user.id,
            action_type="BAD_WORD",
            reason="Used bad word(s): " + ", ".join(words),
            guild_id=message.guild.id,
        )

    async def reject(self, interaction, message):
        embed = error_embed(message)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="warnz", description="Warn a user and notify them")
    @app_commands.describe(user="Username, mention or user ID", reason="Reason for the warning")
    async def warnz(
        self,
        interaction: discord.Interaction,
        user: app_commands.Range[str, 1, 100],
        reason: app_commands.Range[str, 1, 400],
    ):
        log_command(interaction.user, "/warnz", interaction.channel, f"user={user}, reason={reason}")
        if not can_warn_or_view_history(interaction.user):
            await self.reject(interaction, "You do not have permission to use this command.")
            return
        await interaction.response.defer()
        target, target_name, target_id = await resolve_user(interaction.guild, self.bot, user)
        actual_id = target_id or getattr(target, "id", None)
        if not actual_id:
            await self.reject(interaction, f"No user matches `{user}`.")
            return
        if not can_moderate_target(interaction.user, target or actual_id):
            await self.reject(
                interaction,
                "You cannot warn yourself, the server owner or a member with an equal or higher role.",
            )
            return
        clean_reason = " ".join(reason.split())[:400]
        try:
            approval = await queue_moderation_approval(
                self.bot,
                interaction.guild,
                interaction.user,
                "WARN",
                actual_id,
                target_name,
                clean_reason,
            )
        except RuntimeError as error:
            await self.reject(interaction, str(error))
            return
        if approval:
            await interaction.followup.send(embed=approval_queued_embed(approval), ephemeral=True)
            return
        uuid, dm_sent = await perform_action(
            interaction.guild,
            interaction.user,
            "WARN",
            target or actual_id,
            target_name,
            clean_reason,
        )
        await interaction.followup.send(
            embed=case_embed(
                "WARN", target or actual_id, target_name, interaction.user, clean_reason, uuid, dm_sent=dm_sent
            )
        )

    @app_commands.command(name="warnremovez", description="Remove one or all warnings of a user")
    @app_commands.describe(
        user="Username, mention, user ID or warning case ID",
        warn_id="Case ID of one warning, leave empty to remove all",
        reason="Reason for the removal",
    )
    async def warnremovez(
        self,
        interaction: discord.Interaction,
        user: app_commands.Range[str, 1, 100],
        warn_id: app_commands.Range[str, 1, 100] | None = None,
        reason: app_commands.Range[str, 1, 400] = "No reason given",
    ):
        log_command(
            interaction.user,
            "/warnremovez",
            interaction.channel,
            f"user={user}, warn_id={warn_id}, reason={reason}",
        )
        if not can_warn_or_view_history(interaction.user):
            await self.reject(interaction, "You do not have permission to use this command.")
            return
        await interaction.response.defer(ephemeral=True)
        if looks_like_case_id(user):
            found = await get_infraction_by_uuid(user.strip(), interaction.guild.id)
            if found:
                warn_id = user.strip()
                user = str(found["user_id"])
        target, target_name, target_id = await resolve_user(interaction.guild, self.bot, user)
        actual_id = target_id or getattr(target, "id", None)
        if not actual_id:
            await self.reject(interaction, f"No user matches `{user}`.")
            return
        clean_reason = " ".join(reason.split())[:400]
        try:
            approval = await queue_moderation_approval(
                self.bot,
                interaction.guild,
                interaction.user,
                "WARNING_REMOVE",
                actual_id,
                target_name,
                clean_reason,
                {"warn_id": warn_id},
            )
        except RuntimeError as error:
            await self.reject(interaction, str(error))
            return
        if approval:
            await interaction.followup.send(embed=approval_queued_embed(approval), ephemeral=True)
            return
        removed, records = await remove_user_warning(
            actual_id, warn_id=warn_id, guild_id=interaction.guild.id
        )
        if not removed:
            message = (
                f"No warning with case ID `{warn_id}` exists for **{target_name}**."
                if warn_id
                else f"**{target_name}** has no warnings."
            )
            await self.reject(interaction, message)
            return
        removed_uuid = records[0]["uuid"] if len(records) == 1 else None
        log_mod(
            "WARNING_REMOVE",
            interaction.user,
            target or target_name,
            reason=clean_reason,
            extra=f"removed={removed}, uuid={removed_uuid}",
        )
        dm_sent = False
        if isinstance(target, (discord.Member, discord.User)):
            dm_sent = (
                await send_dm(
                    target,
                    member_notice(
                        interaction.guild,
                        "Warning Removed",
                        (
                            "One warning on your account was removed."
                            if removed == 1
                            else f"{removed} warnings on your account were removed."
                        ),
                        color=SUCCESS,
                        fields=(("Reason", clean_reason, False),),
                        footer="Moderation",
                    ),
                    "Warning removal notice",
                )
                == "sent"
            )
        await interaction.followup.send(
            embed=build(
                f"Warning Removed: {target_name}",
                None,
                color=SUCCESS,
                fields=(
                    ("Member", f"<@{actual_id}>"),
                    ("Moderator", interaction.user.mention),
                    ("Removed", f"{removed} warning" if removed == 1 else f"{removed} warnings"),
                    ("Case ID", f"`{removed_uuid}`" if removed_uuid else None, False),
                    ("Reason", clean_reason, False),
                    ("Member Notified", "Yes" if dm_sent else "No, direct messages are closed"),
                ),
                footer="Moderation",
            )
        )


async def setup(bot):
    await bot.add_cog(ModerationWarnings(bot))
