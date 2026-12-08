from datetime import datetime, timezone
from time import monotonic

import discord
from discord import app_commands
from discord.ext import commands

from utils.database import get_all_afk_user_ids, process_afk_message, set_afk_status
from utils.embeds import SUCCESS, build, relative
from utils.embeds import error as error_embed
from utils.logger import log_interaction

MENTION_COOLDOWN_SECONDS = 5


def afk_duration(set_at, now=None):
    now_value = now or datetime.now(timezone.utc)
    try:
        started = datetime.fromisoformat(set_at)
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return "an unknown duration"
    if now_value.tzinfo is None:
        now_value = now_value.replace(tzinfo=timezone.utc)
    seconds = max(0, int((now_value - started).total_seconds()))
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        value, seconds = divmod(seconds, size)
        if value:
            parts.append(f"{value}{unit}")
    return " ".join(parts) or "0s"


class AFK(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.mention_cooldowns = {}
        self.afk_users = set()
        self.afk_cache_loaded = False

    @commands.Cog.listener()
    async def on_ready(self):
        if self.afk_cache_loaded:
            return
        self.afk_users = await get_all_afk_user_ids()
        self.afk_cache_loaded = True

    @app_commands.command(name="setafkz", description="Set your AFK status for this server")
    @app_commands.describe(reason="Why you are away")
    async def setafkz(
        self, interaction: discord.Interaction, reason: app_commands.Range[str, 2, 300]
    ):
        if interaction.guild is None:
            await interaction.response.send_message(
                embed=error_embed("This command only works inside a server."),
                ephemeral=True,
            )
            return
        clean_reason = " ".join(reason.split())
        await set_afk_status(
            interaction.guild.id,
            interaction.user.id,
            clean_reason,
            discord.utils.utcnow().isoformat(),
        )
        self.afk_users.add((interaction.guild.id, interaction.user.id))
        log_interaction(
            interaction.user, "setafkz", interaction.channel, details=f"Reason: {clean_reason}"
        )
        await interaction.response.send_message(
            embed=build(
                "AFK Enabled",
                f"{interaction.user.mention} is now AFK. The status clears with your next message.",
                fields=(("Reason", clean_reason, False),),
                footer="AFK",
                thumbnail=interaction.user.display_avatar.url,
            )
        )

    def cooldown_passed(self, message, user_id):
        key = (message.guild.id, message.channel.id, message.author.id, user_id)
        now = monotonic()
        if now - self.mention_cooldowns.get(key, 0) < MENTION_COOLDOWN_SECONDS:
            return False
        self.mention_cooldowns[key] = now
        if len(self.mention_cooldowns) > 5000:
            self.mention_cooldowns = {
                key: value
                for key, value in self.mention_cooldowns.items()
                if now - value < 300
            }
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        mentioned_ids = {
            member.id
            for member in message.mentions
            if member.id != message.author.id and not member.bot
        }
        author_key = (message.guild.id, message.author.id)
        if (
            self.afk_cache_loaded
            and author_key not in self.afk_users
            and not any(
                (message.guild.id, user_id) in self.afk_users for user_id in mentioned_ids
            )
        ):
            return
        removed, records = await process_afk_message(
            message.guild.id, message.author.id, mentioned_ids
        )
        if removed:
            self.afk_users.discard(author_key)
            now = discord.utils.utcnow()
            await message.channel.send(
                embed=build(
                    f"Welcome back, {message.author.name}",
                    f"You were AFK for **{afk_duration(removed['set_at'], now)}**.",
                    color=SUCCESS,
                    footer="AFK",
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        active = [
            record
            for record in records
            if self.cooldown_passed(message, record["user_id"])
        ]
        if not active:
            return
        embeds = []
        for record in active[:10]:
            member = message.guild.get_member(record["user_id"])
            name = member.mention if member else f"<@{record['user_id']}>"
            embeds.append(
                build(
                    "AFK",
                    f"{name} is away since {relative(record['set_at'])}.",
                    fields=(("Reason", record["reason"], False),),
                    footer="AFK",
                    timestamp=False,
                )
            )
        await message.channel.send(
            embeds=embeds, allowed_mentions=discord.AllowedMentions.none()
        )


async def setup(bot):
    await bot.add_cog(AFK(bot))
