from datetime import timedelta

import discord

from utils.database import add_infraction, remove_infraction_by_uuid
from utils.embeds import DANGER, SUCCESS, WARNING, build, icon_url, member_notice
from utils.governance import appeal_view
from utils.logger import log_mod
from utils.members import send_dm

MAX_TIMEOUT_SECONDS = 2_419_200
ACTIONS = {
    "BAN": {"label": "Ban", "past": "banned from", "color": DANGER, "appeal": True},
    "UNBAN": {"label": "Unban", "past": "unbanned from", "color": SUCCESS, "appeal": False},
    "KICK": {"label": "Kick", "past": "kicked from", "color": WARNING, "appeal": True},
    "TIMEOUT": {"label": "Timeout", "past": "timed out in", "color": WARNING, "appeal": True},
    "WARN": {"label": "Warning", "past": "warned in", "color": WARNING, "appeal": True},
}


def target_id_of(target):
    if isinstance(target, int):
        return target
    return getattr(target, "id", None)


def case_embed(action, target, target_name, moderator, reason, uuid, dm_sent=None, duration=None):
    meta = ACTIONS[action]
    fields = [
        ("Member", f"<@{target_id_of(target)}>"),
        ("Moderator", moderator.mention),
    ]
    if duration:
        fields.append(("Duration", duration))
    fields.append(("Reason", reason, False))
    fields.append(("Case ID", f"`{uuid}`", False))
    if dm_sent is not None:
        fields.append(("Member Notified", "Yes" if dm_sent else "No, direct messages are closed"))
    return build(
        f"{meta['label']}: {target_name}",
        None,
        color=meta["color"],
        fields=fields,
        footer="Moderation",
        thumbnail=icon_url(target),
    )


def notice_embed(guild, action, reason, uuid, duration=None):
    meta = ACTIONS[action]
    fields = []
    if duration:
        fields.append(("Duration", duration))
    fields.append(("Reason", reason, False))
    fields.append(("Case ID", f"`{uuid}`", False))
    return member_notice(
        guild,
        meta["label"],
        f"You were {meta['past']} **{guild.name}**.",
        color=meta["color"],
        fields=fields,
        footer="Moderation",
    )


async def notify_target(target, guild, action, reason, uuid, duration=None):
    if not isinstance(target, (discord.Member, discord.User)):
        return False
    view = appeal_view(guild.id, uuid) if ACTIONS[action]["appeal"] else None
    result = await send_dm(
        target,
        notice_embed(guild, action, reason, uuid, duration),
        f"{ACTIONS[action]['label']} notice",
        view=view,
    )
    return result == "sent"


async def perform_action(
    guild,
    moderator,
    action,
    target,
    target_name,
    reason,
    duration_seconds=None,
    duration_text=None,
):
    target_id = target_id_of(target)
    record_reason = f"{reason} | Duration: {duration_text}" if duration_text else reason
    uuid = await add_infraction(
        user_id=target_id,
        moderator_id=moderator.id,
        action_type=action,
        reason=record_reason,
        guild_id=guild.id,
    )
    audit_reason = f"{reason} | Moderator: {moderator} ({moderator.id})"
    dm_sent = False
    if action in {"KICK", "BAN"}:
        dm_sent = await notify_target(target, guild, action, reason, uuid)
    try:
        if action == "BAN":
            member = target if isinstance(target, (discord.Member, discord.User)) else None
            await guild.ban(
                member or discord.Object(id=target_id),
                reason=audit_reason,
                delete_message_seconds=7 * 86400,
            )
        elif action == "UNBAN":
            await guild.unban(discord.Object(id=target_id), reason=audit_reason)
        elif action == "KICK":
            await target.kick(reason=audit_reason)
        elif action == "TIMEOUT":
            await target.timeout(timedelta(seconds=duration_seconds), reason=audit_reason)
    except Exception:
        await remove_infraction_by_uuid(uuid, guild.id)
        raise
    if action in {"TIMEOUT", "WARN"}:
        dm_sent = await notify_target(target, guild, action, reason, uuid, duration_text)
    log_mod(
        action,
        moderator,
        target or target_name,
        reason=reason,
        extra=f"uuid={uuid}, dm={dm_sent}, duration={duration_text or 'n/a'}",
    )
    return uuid, dm_sent
