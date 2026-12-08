import os
import re
from datetime import datetime, timedelta

import discord
import pytz

import config
from cogs.transcript import create_transcript
from utils.embeds import (
    SUCCESS,
    WARNING,
    apply_ticket_status,
    build,
    member_notice,
    ticket_claimed_dm,
    ticket_closed,
    ticket_closed_dm,
    ticket_created,
    ticket_reopened,
)
from utils.logger import (
    log_exception,
    log_perm,
    log_ticket,
    log_transcript,
    ticket_claim_report,
    ticket_close_report,
    ticket_delete_report,
    ticket_reopen_report,
    ticket_report,
)
from utils.members import is_online, owner_from_topic, resolve_member, send_dm
from utils.permissions import is_staff
from utils.ticket_database import (
    auto_assign_ticket,
    close_ticket,
    create_ticket_record,
    get_latest_closed_ticket_for_user_type,
    get_next_ticket_number,
    get_open_ticket_for_user,
    get_staff_availability,
    get_ticket_owner,
    get_ticket_record,
    mark_ticket_deleted,
    reopen_ticket,
    set_ticket_control_message,
)
from views import ticket_buttons

OWNER_ALLOW = {
    "view_channel": True,
    "send_messages": True,
    "read_message_history": True,
}
OWNER_DENY = {"view_channel": False, "send_messages": False}


class TicketError(Exception):
    def __init__(self, message, reference=None):
        super().__init__(message)
        self.message = message
        self.reference = reference

    def user_message(self):
        if self.reference:
            return f"{self.message} Error reference: `{self.reference}`"
        return self.message


def guild_timezone(guild_id):
    return pytz.timezone(config.get_timezone(guild_id))


def now_iso(guild_id):
    return datetime.now(guild_timezone(guild_id)).isoformat()


def channel_prefix(application):
    for token in re.split(r"[^a-z0-9]+", str(application).lower()):
        if token:
            return token[:12]
    return "ticket"


def controls_for(record):
    if record["status"] == "closed":
        return ticket_buttons.ClosedTicketButtons()
    return ticket_buttons.TicketButtons(claimed_by=record["claimed_by"])


async def channel_notice(channel, embed, content=None):
    try:
        return await channel.send(content=content, embed=embed)
    except discord.HTTPException as error:
        log_exception(
            "TICKET",
            error,
            guild=channel.guild,
            channel=channel,
            context=f"Ticket notice failed: {embed.title}",
        )
        return None


async def notify_owner(channel, owner_id, embed, subject):
    member = await resolve_member(channel.guild, owner_id)
    if member is None:
        return False
    return await send_dm(member, embed, subject) == "sent"


async def sync_controls(channel, record, message=None):
    if message is None:
        message_id = record.get("control_message_id")
        if not message_id:
            return False
        try:
            message = await channel.fetch_message(message_id)
        except discord.HTTPException as error:
            log_exception(
                "VIEW",
                error,
                guild=channel.guild,
                channel=channel,
                context="Ticket control message lookup failed",
            )
            return False
    try:
        if message.embeds:
            embed = message.embeds[0]
            apply_ticket_status(embed, record.get("claimed_by"))
            await message.edit(embed=embed, view=controls_for(record))
        else:
            await message.edit(view=controls_for(record))
    except discord.HTTPException as error:
        log_exception(
            "VIEW",
            error,
            guild=channel.guild,
            channel=channel,
            context="Ticket control update failed",
        )
        return False
    return True


async def announce_claim(channel, owner_id, staff, bot, description):
    await channel_notice(
        channel, build("Ticket Claimed", description, color=SUCCESS, footer="Ticket")
    )
    ticket_claim_report(channel, staff, owner_id, bot)
    await notify_owner(
        channel,
        owner_id,
        ticket_claimed_dm(channel.guild, channel, staff, getattr(bot, "user", None)),
        "Ticket claimed",
    )


async def announce_release(channel, owner_id, staff, bot):
    await channel_notice(
        channel,
        build(
            "Ticket Released",
            f"{staff.mention} released this ticket. Any staff member can claim it.",
            color=WARNING,
            footer="Ticket",
        ),
    )
    log_ticket("Unclaimed", channel, staff, details=f"applicant={owner_id or 'Unknown'}")
    await notify_owner(
        channel,
        owner_id,
        member_notice(
            channel.guild,
            "Ticket Update",
            f"Your ticket {channel.mention} is waiting for the next available staff member.",
            color=WARNING,
        ),
        "Ticket released",
    )


async def set_owner_access(channel, member, allow):
    if member is None:
        return
    await channel.set_permissions(member, **(OWNER_ALLOW if allow else OWNER_DENY))
    log_perm(channel, member, "Access restored" if allow else "Access removed")


async def move_channel(channel, category_id):
    category = channel.guild.get_channel(category_id)
    if category is not None and channel.category != category:
        await channel.edit(category=category)
    return category


async def delete_message(channel, message_id, context):
    if not message_id:
        return
    try:
        message = await channel.fetch_message(message_id)
        await message.delete()
    except discord.NotFound:
        return
    except discord.HTTPException as error:
        log_exception(
            "TICKET", error, guild=channel.guild, channel=channel, context=context
        )


async def discard_channel(channel, reason):
    try:
        await channel.delete(reason=reason)
    except discord.HTTPException as error:
        log_exception(
            "TICKET",
            error,
            guild=channel.guild,
            channel=channel,
            context="Failed to remove an unusable ticket channel",
        )


def ticket_overwrites(guild, user):
    guild_config = config.get_guild_config(guild.id)
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        user: discord.PermissionOverwrite(**OWNER_ALLOW),
    }
    if guild.me:
        overwrites[guild.me] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            manage_channels=True,
            read_message_history=True,
            embed_links=True,
            attach_files=True,
        )
    owner_roles = set(guild_config["OWNER_ROLES"])
    staff_roles = owner_roles | {
        guild_config["MOD_ROLE"],
        guild_config["TRIAL_MOD_ROLE"],
    }
    for role_id in staff_roles:
        role = guild.get_role(role_id)
        if role is None:
            continue
        overwrites[role] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True if role_id in owner_roles else None,
        )
    return overwrites


async def resolve_channel(guild, channel_id):
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except discord.NotFound:
            return None
    return channel if isinstance(channel, discord.TextChannel) else None


async def existing_ticket_channel(guild, user_id, application):
    record = await get_open_ticket_for_user(guild.id, user_id, application)
    if record is None:
        return None
    channel = await resolve_channel(guild, record["channel_id"])
    if channel is None:
        await mark_ticket_deleted(record["channel_id"])
    return channel


async def recent_closed_ticket(guild, user_id, application):
    record = await get_latest_closed_ticket_for_user_type(
        guild.id, user_id, application
    )
    if not record or not record["closed_at"]:
        return None
    timezone = guild_timezone(guild.id)
    try:
        closed_at = datetime.fromisoformat(record["closed_at"])
    except (TypeError, ValueError):
        return None
    if closed_at.tzinfo is None:
        closed_at = timezone.localize(closed_at)
    if datetime.now(timezone) - closed_at > timedelta(hours=config.TICKET_REOPEN_HOURS):
        return None
    try:
        return await resolve_channel(guild, record["channel_id"])
    except discord.HTTPException:
        return None


async def auto_assign(channel, guild, claimed_at):
    candidates = []
    for record in await get_staff_availability(guild.id):
        member = guild.get_member(record["user_id"])
        if (
            member
            and record["status"] == "Available"
            and is_staff(member)
            and is_online(member)
        ):
            candidates.append(member.id)
    return await auto_assign_ticket(channel.id, guild.id, candidates, claimed_at)


async def open_ticket(guild, user, application, form_response, bot):
    guild_config = config.get_guild_config(guild.id)
    category = guild.get_channel(guild_config["TICKET_CATEGORY_ID"])
    if category is None:
        raise TicketError(
            "The ticket category is missing. An administrator can run `/setup repair`."
        )
    number = await get_next_ticket_number(guild.id)
    try:
        channel = await guild.create_text_channel(
            name=f"{channel_prefix(application)}-{number:03d}",
            category=category,
            overwrites=ticket_overwrites(guild, user),
            topic=f"ticket_owner:{user.id}",
        )
    except discord.Forbidden as error:
        reference = log_exception(
            "PERMISSION",
            error,
            guild=guild,
            user=user,
            context="Ticket channel creation was forbidden",
        )
        raise TicketError(
            "I am missing the permission to create channels.", reference
        ) from error
    except discord.HTTPException as error:
        reference = log_exception(
            "TICKET", error, guild=guild, user=user, context="Ticket channel creation failed"
        )
        raise TicketError("The ticket channel could not be created.", reference) from error
    log_ticket("Channel Created", channel, user, details=f"Category: {category.name}")

    created_at = now_iso(guild.id)
    try:
        ticket_uuid = await create_ticket_record(
            channel.id,
            guild.id,
            user.id,
            application,
            created_at,
            form_response=form_response,
        )
    except Exception as error:
        reference = log_exception(
            "DATABASE",
            error,
            guild=guild,
            channel=channel,
            user=user,
            context="Ticket record creation failed",
        )
        await discard_channel(channel, "Ticket record creation failed")
        raise TicketError("The ticket could not be saved.", reference) from error

    assigned_id = None
    if guild_config.get("AUTO_ASSIGN_TICKETS"):
        try:
            assigned_id = await auto_assign(channel, guild, created_at)
        except Exception as error:
            log_exception(
                "TICKET",
                error,
                guild=guild,
                channel=channel,
                user=user,
                context="Automatic ticket assignment failed",
            )

    embed = ticket_created(user, application, ticket_uuid, custom_answers=form_response)
    apply_ticket_status(embed, assigned_id)
    try:
        message = await channel.send(
            content=user.mention,
            embed=embed,
            view=ticket_buttons.TicketButtons(claimed_by=assigned_id),
        )
    except discord.HTTPException as error:
        reference = log_exception(
            "TICKET",
            error,
            guild=guild,
            channel=channel,
            user=user,
            context="Initial ticket message failed",
        )
        await mark_ticket_deleted(channel.id)
        await discard_channel(channel, "Ticket initialization failed")
        raise TicketError("The ticket could not be initialized.", reference) from error
    try:
        await set_ticket_control_message(channel.id, message.id)
    except Exception as error:
        log_exception(
            "DATABASE",
            error,
            guild=guild,
            channel=channel,
            user=user,
            context="Ticket control message could not be stored",
        )
    ticket_report(user, application, channel, bot=bot)

    if assigned_id:
        staff = await resolve_member(guild, assigned_id)
        if staff:
            await announce_claim(
                channel,
                user.id,
                staff,
                bot,
                f"{staff.mention} was assigned automatically because they have the lowest open workload.",
            )
    return channel, ticket_uuid


async def create_close_transcript(channel):
    try:
        path = await create_transcript(channel)
        if (
            path
            and os.path.exists(path)
            and os.path.getsize(path) > config.TRANSCRIPT_UPLOAD_LIMIT
        ):
            log_transcript(
                "Transcript exceeded the upload limit",
                channel,
                details="Generating a lightweight transcript",
            )
            path = await create_transcript(channel, lightweight=True)
        return path if path and os.path.exists(path) else None
    except Exception as error:
        log_exception(
            "TRANSCRIPT",
            error,
            guild=channel.guild,
            channel=channel,
            context="Close transcript generation failed",
        )
        return None


async def send_close_notice(member, channel, moderator, reason, transcript_path, bot):
    subject = f"Ticket #{channel.name} closed"
    bot_user = getattr(bot, "user", None)
    if transcript_path:
        embed = ticket_closed_dm(channel.guild, channel, moderator, reason, True, bot_user)
        result = await send_dm(member, embed, subject, file=discord.File(transcript_path))
        if result == "sent":
            return True
        if result == "forbidden":
            return False
    embed = ticket_closed_dm(channel.guild, channel, moderator, reason, False, bot_user)
    return await send_dm(member, embed, subject) == "sent"


async def close_ticket_channel(
    channel, moderator, reason, bot, expected_warned_at=None
):
    guild = channel.guild
    log_ticket("Closing Initiated", channel, moderator, details=f"Reason: {reason}")
    if not await close_ticket(
        channel.id,
        now_iso(guild.id),
        moderator.id,
        reason,
        expected_warned_at=expected_warned_at,
    ):
        return False

    original_category = channel.category
    try:
        owner_id = await get_ticket_owner(channel.id)
        member = await resolve_member(guild, owner_id)
    except Exception as error:
        await reopen_ticket(channel.id)
        raise RuntimeError("Failed to resolve the ticket owner") from error

    transcript_path = await create_close_transcript(channel)
    created_messages = []

    async def rollback():
        try:
            await reopen_ticket(channel.id)
        except Exception as error:
            log_exception(
                "DATABASE",
                error,
                guild=guild,
                channel=channel,
                context="Ticket state could not be restored after a failed close",
            )
        for message in created_messages:
            try:
                await message.delete()
            except discord.HTTPException:
                continue
        try:
            if channel.category != original_category:
                await channel.edit(category=original_category)
            await set_owner_access(channel, member, allow=True)
        except discord.HTTPException as error:
            log_exception(
                "TICKET",
                error,
                guild=guild,
                channel=channel,
                context="Ticket channel could not be restored after a failed close",
            )

    try:
        await set_owner_access(channel, member, allow=False)
        archive_id = config.get_archive_category_id(guild.id)
        if await move_channel(channel, archive_id) is None:
            log_ticket(
                "Archive Category Missing",
                channel,
                moderator,
                details=f"Category ID: {archive_id}",
            )
        message = await channel.send(
            embed=ticket_closed(moderator, reason, applicant=member),
            file=discord.File(transcript_path) if transcript_path else discord.utils.MISSING,
            view=ticket_buttons.ClosedTicketButtons(),
        )
        created_messages.append(message)
        await set_ticket_control_message(channel.id, message.id)
    except Exception as error:
        await rollback()
        raise RuntimeError("Ticket close failed and was rolled back") from error

    if member and not await send_close_notice(
        member, channel, moderator, reason, transcript_path, bot
    ):
        await channel_notice(
            channel,
            build(
                "Notice Not Delivered",
                f"{member.mention} could not be reached by direct message. The transcript above stays available.",
                color=WARNING,
                footer="Ticket",
            ),
        )
    ticket_close_report(channel, moderator, owner_id, reason, transcript_path, bot)
    return True


async def reopen_ticket_channel(channel, moderator, bot, source_message=None):
    guild = channel.guild
    record = await get_ticket_record(channel.id)
    if record is None or record["status"] != "closed":
        return None
    if not await reopen_ticket(channel.id, now_iso(guild.id)):
        return None
    member = await resolve_member(guild, record["user_id"])
    control_message = None

    async def rollback():
        if control_message is not None:
            try:
                await control_message.delete()
            except discord.HTTPException as error:
                log_exception(
                    "TICKET",
                    error,
                    guild=guild,
                    channel=channel,
                    context="Reopen rollback could not delete the control message",
                )
        try:
            await close_ticket(
                channel.id,
                record["closed_at"] or now_iso(guild.id),
                record["closed_by"],
                record["close_reason"] or "Reopen recovery",
            )
            if record["control_message_id"]:
                await set_ticket_control_message(channel.id, record["control_message_id"])
            await set_owner_access(channel, member, allow=False)
            await move_channel(channel, config.get_archive_category_id(guild.id))
        except Exception as error:
            log_exception(
                "TICKET",
                error,
                guild=guild,
                channel=channel,
                context="Ticket reopen rollback failed",
            )

    try:
        await set_owner_access(channel, member, allow=True)
        await move_channel(channel, config.get_ticket_category_id(guild.id))
        control_message = await channel.send(
            content=member.mention if member else None,
            embed=ticket_reopened(applicant=member),
            view=ticket_buttons.TicketButtons(claimed_by=record["claimed_by"]),
        )
        await set_ticket_control_message(channel.id, control_message.id)
    except Exception as error:
        await rollback()
        raise RuntimeError("Ticket reopen failed and was rolled back") from error

    stale = {record["control_message_id"], getattr(source_message, "id", None)}
    for message_id in stale - {None, control_message.id}:
        await delete_message(channel, message_id, "Archived ticket controls could not be removed")
    ticket_reopen_report(channel, moderator, record["user_id"], bot)
    return {"member": member, "message": control_message, "record": record}


async def delete_ticket_channel(channel, moderator, bot):
    owner_id = owner_from_topic(channel)
    if owner_id is None:
        try:
            owner_id = await get_ticket_owner(channel.id)
        except Exception as error:
            log_exception(
                "DATABASE",
                error,
                guild=channel.guild,
                channel=channel,
                context="Ticket owner lookup failed before deletion",
            )
    name = channel.name
    await channel.delete(reason=f"Ticket deleted by {moderator}")
    await mark_ticket_deleted(channel.id)
    ticket_delete_report(name, moderator, owner_id, bot)
