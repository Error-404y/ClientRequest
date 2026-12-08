import discord
from discord import app_commands
from discord.ext import commands

from utils.database import (
    get_infraction_by_uuid,
    get_ticket_by_uuid,
    get_user_infractions,
    get_user_stats,
    remove_infraction_by_uuid,
)
from utils.embeds import (
    DANGER,
    NEUTRAL,
    PRIMARY,
    SUCCESS,
    WARNING,
    build,
    icon_url,
    relative,
)
from utils.embeds import error as error_embed
from utils.governance import approval_queued_embed, queue_moderation_approval
from utils.logger import log_command, log_mod
from utils.members import resolve_user
from utils.moderation import ACTIONS
from utils.permissions import can_warn_or_view_history

ACTION_TYPES = {"BAN", "UNBAN", "KICK", "TIMEOUT"}


def normalize_uuid(value):
    return str(value or "").strip().strip("`").strip()


def short_id(uuid):
    return str(uuid or "")[-12:] or "unknown"


def record_line(record, guild=None, with_moderator=False):
    line = f"`{short_id(record.get('uuid'))}` {record['timestamp']}: {str(record['reason'])[:90]}"
    if with_moderator and guild is not None:
        moderator = guild.get_member(record["moderator_id"])
        line += f" by {moderator.display_name if moderator else record['moderator_id']}"
    return line


def record_list(records, limit, guild=None, with_moderator=False):
    lines = [record_line(record, guild, with_moderator) for record in records[:limit]]
    if len(records) > limit:
        lines.append(f"and {len(records) - limit} more")
    return "\n".join(lines) or "None"


def risk_summary(warnings, actions, bad_words):
    if len(warnings) >= 3 or len(actions) >= 2:
        return "High", DANGER
    if warnings or bad_words >= 3:
        return "Medium", WARNING
    return "Low", SUCCESS


async def history_embed(guild, target, target_name, target_id):
    stats = await get_user_stats(target_id, guild_id=guild.id)
    infractions = await get_user_infractions(target_id, guild_id=guild.id)
    warnings = [item for item in infractions if item["action_type"] == "WARN"]
    actions = [item for item in infractions if item["action_type"] in ACTION_TYPES]
    flagged = [item for item in infractions if item["action_type"] == "BAD_WORD"]
    risk, color = risk_summary(warnings, actions, stats["bad_word_count"])
    fields = [
        ("Risk", risk),
        ("Messages", str(stats["message_count"])),
        ("Flagged Words", str(stats["bad_word_count"])),
        ("Last Active", stats["last_active"]),
        (f"Warnings ({len(warnings)})", record_list(warnings, 5, guild, True), False),
        (f"Actions ({len(actions)})", record_list(actions, 5), False),
    ]
    if flagged:
        fields.append((f"Flagged Messages ({len(flagged)})", record_list(flagged, 3), False))
    return build(
        f"History: {target_name}",
        f"<@{target_id}>",
        color=color,
        fields=fields,
        footer=f"Moderation | ID {target_id}",
        thumbnail=icon_url(target),
    )


def infraction_embed(infraction):
    action = str(infraction["action_type"]).upper()
    meta = ACTIONS.get(action, {"label": action.replace("_", " ").title(), "color": PRIMARY})
    return build(
        f"{meta['label']} Case",
        None,
        color=meta["color"],
        fields=(
            ("Member", f"<@{infraction['user_id']}>"),
            ("Moderator", f"<@{infraction['moderator_id']}>"),
            ("Date", infraction["timestamp"]),
            ("Reason", infraction["reason"] or "No reason given", False),
            ("Case ID", f"`{infraction['uuid']}`", False),
        ),
        footer="Moderation",
    )


def ticket_embed(ticket):
    status = str(ticket["status"] or "unknown")
    color = {"open": SUCCESS, "closed": NEUTRAL}.get(status, PRIMARY)
    fields = [
        ("Member", f"<@{ticket['user_id']}>"),
        ("Type", ticket["application"]),
        ("Status", status.title()),
        ("Priority", ticket["priority"] or "Not set"),
        ("Label", ticket["label"] or "Not assigned"),
        ("Channel", f"<#{ticket['channel_id']}>"),
        ("Created", relative(ticket["created_at"])),
        ("Claimed By", f"<@{ticket['claimed_by']}>" if ticket["claimed_by"] else "Nobody"),
    ]
    if ticket["closed_by"]:
        fields.append(("Closed By", f"<@{ticket['closed_by']}>"))
    if ticket["closed_at"]:
        fields.append(("Closed", relative(ticket["closed_at"])))
    if ticket["close_reason"]:
        fields.append(("Close Reason", ticket["close_reason"], False))
    if ticket["form_response"]:
        answers = "\n".join(
            f"**{item.get('question', 'Question')}**: {item.get('answer', 'Not provided')}"
            for item in ticket["form_response"]
        )
        fields.append(("Form Answers", answers, False))
    fields.append(("Ticket ID", f"`{ticket['uuid']}`", False))
    return build("Ticket", None, color=color, fields=fields, footer="Tickets")


class ModerationHistory(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="historyz", description="Show the moderation history of a user")
    @app_commands.describe(user="Username, mention or user ID, empty for yourself")
    async def historyz(self, interaction: discord.Interaction, user: str | None = None):
        log_command(interaction.user, "/historyz", interaction.channel, f"user={user}")
        if not can_warn_or_view_history(interaction.user):
            await interaction.response.send_message(
                embed=error_embed("You do not have permission to view user history."),
                ephemeral=True,
            )
            return
        search = user or str(interaction.user.id)
        target, target_name, target_id = await resolve_user(interaction.guild, self.bot, search)
        actual_id = target_id or getattr(target, "id", None)
        if not actual_id:
            await interaction.response.send_message(
                embed=error_embed(f"No user matches `{search}`."), ephemeral=True
            )
            return
        await interaction.response.defer()
        await interaction.followup.send(
            embed=await history_embed(interaction.guild, target, target_name, actual_id)
        )

    @app_commands.command(
        name="infraction", description="Look up a case ID or ticket ID, or remove a case"
    )
    @app_commands.describe(uuid="Case ID or ticket ID", action="View or remove the case")
    @app_commands.choices(
        action=[
            app_commands.Choice(name="View", value="view"),
            app_commands.Choice(name="Remove", value="remove"),
        ]
    )
    async def infraction(
        self,
        interaction: discord.Interaction,
        uuid: str,
        action: app_commands.Choice[str] | None = None,
    ):
        action_value = action.value if action else "view"
        log_command(
            interaction.user, "/infraction", interaction.channel, f"uuid={uuid}, action={action_value}"
        )
        if not can_warn_or_view_history(interaction.user):
            await interaction.response.send_message(
                embed=error_embed("You do not have permission to use this command."),
                ephemeral=True,
            )
            return
        value = normalize_uuid(uuid)
        if not value:
            await interaction.response.send_message(
                embed=error_embed("Enter a case ID or ticket ID."), ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        embed = await self.lookup(interaction.guild, interaction.user, value, action_value)
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def lookup(self, guild, actor, value, action):
        infraction = await get_infraction_by_uuid(value, guild.id)
        if infraction and int(infraction["guild_id"]) == guild.id:
            if action != "remove":
                return infraction_embed(infraction)
            try:
                approval = await queue_moderation_approval(
                    self.bot,
                    guild,
                    actor,
                    "INFRACTION_REMOVE",
                    infraction["user_id"],
                    str(infraction["user_id"]),
                    f"Remove infraction {infraction['uuid']}",
                    {"uuid": infraction["uuid"]},
                )
            except RuntimeError as error:
                return error_embed(str(error))
            if approval:
                return approval_queued_embed(approval)
            removed = await remove_infraction_by_uuid(value, guild.id)
            if not removed:
                return error_embed(f"Case `{value}` could not be removed.")
            log_mod(
                "INFRACTION_REMOVE",
                actor,
                removed["user_id"],
                reason=f"Removed case {removed['uuid']}",
            )
            return build(
                "Case Removed",
                None,
                color=SUCCESS,
                fields=(
                    ("Member", f"<@{removed['user_id']}>"),
                    ("Type", ACTIONS.get(removed["action_type"], {}).get("label", removed["action_type"])),
                    ("Reason", removed["reason"] or "No reason given", False),
                    ("Case ID", f"`{removed['uuid']}`", False),
                ),
                footer="Moderation",
            )
        ticket = await get_ticket_by_uuid(value, guild.id)
        if ticket and int(ticket["guild_id"]) == guild.id:
            if action == "remove":
                return error_embed("Ticket records cannot be removed with this command.")
            return ticket_embed(ticket)
        return error_embed(f"No case or ticket matches `{value}`.")


async def setup(bot):
    await bot.add_cog(ModerationHistory(bot))
