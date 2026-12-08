from datetime import datetime, timezone

import discord

import config

PRIMARY = discord.Color(0x5865F2)
SUCCESS = discord.Color(0x57F287)
WARNING = discord.Color(0xFEE75C)
DANGER = discord.Color(0xED4245)
NEUTRAL = discord.Color(0x99AAB5)
ERROR = DANGER

NOT_ASSIGNED = "Not assigned"
WAITING_FOR_STAFF = "Waiting for staff"

TICKET_PROMPTS = {
    "Partnership": (
        "Share your community link, member count and what you expect "
        "from the partnership."
    ),
    "Reports": "Describe what happened and add names, links or screenshots.",
    "Player Reports": "Describe what happened and add names, links or screenshots.",
    "Billing/Issues": "Describe the problem in detail. Screenshots or error messages help.",
    "Issues": "Describe the problem in detail. Screenshots or error messages help.",
    "Questions": "Ask your question here. Staff will answer in this channel.",
}
DEFAULT_PROMPT = "Describe your request here. The staff team has been notified."
ANSWERS_PROMPT = "Your answers are listed below. Add anything else that helps."


def icon_url(target):
    asset = getattr(target, "display_avatar", None) or getattr(target, "icon", None)
    return getattr(asset, "url", None)


def duration(seconds):
    if seconds is None or seconds < 0:
        return "N/A"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def relative(value):
    if value is None:
        return "Unknown"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return f"<t:{int(value.timestamp())}:R>"


def build(
    title,
    description=None,
    *,
    color=PRIMARY,
    fields=(),
    footer=None,
    thumbnail=None,
    author=None,
    timestamp=True,
):
    embed = discord.Embed(title=title, description=description, color=color)
    if timestamp:
        embed.timestamp = discord.utils.utcnow()
    for field in fields:
        name, value = field[0], field[1]
        if value is None or value == "":
            continue
        inline = field[2] if len(field) > 2 else True
        embed.add_field(name=str(name)[:256], value=str(value)[:1024], inline=inline)
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    if author is not None:
        embed.set_author(
            name=str(getattr(author, "name", author))[:256], icon_url=icon_url(author)
        )
    embed.set_footer(text=f"{config.BOT_NAME} | {footer}" if footer else config.BOT_NAME)
    return embed


def error(message, title="Error"):
    return build(title, message, color=DANGER, timestamp=False)


def success(message, title="Done"):
    return build(title, message, color=SUCCESS, timestamp=False)


def member_notice(guild, title, description, color=PRIMARY, fields=(), footer=None):
    return build(
        title, description, color=color, fields=fields, footer=footer, author=guild
    )


def set_field(embed, names, value, inline=True, add=True):
    wanted = {name.casefold() for name in names}
    for index, field in enumerate(embed.fields):
        if str(field.name).casefold() in wanted:
            embed.set_field_at(index, name=field.name, value=value, inline=inline)
            return embed
    if add:
        embed.add_field(name=names[0], value=value, inline=inline)
    return embed


def apply_ticket_label(embed, label):
    return set_field(embed, ("Label", "Ticket Label"), label or NOT_ASSIGNED)


def apply_ticket_status(embed, claimed_by):
    value = f"Claimed by <@{claimed_by}>" if claimed_by else WAITING_FOR_STAFF
    return set_field(embed, ("Status",), value, add=False)


def estimate_response_time(available_staff):
    if available_staff <= 0:
        return "No staff available"
    if available_staff == 1:
        return "20-30 minutes"
    if available_staff == 2:
        return "15-25 minutes"
    if available_staff == 3:
        return "10-20 minutes"
    return "5-15 minutes"


def ticket_panel(bot=None, guild=None, available_staff=0, response_time=None):
    name = guild.name if guild else "Support"
    return build(
        f"{name} Support",
        "Pick a ticket type below. A private channel opens for you and the staff team.",
        fields=(
            ("Staff Available", f"**{available_staff}**"),
            ("Response Time", f"**{response_time or estimate_response_time(0)}**"),
        ),
        footer=config.BOT_CREDITS,
        thumbnail=icon_url(guild) or icon_url(getattr(bot, "user", None)),
        timestamp=False,
    )


def ticket_created(user, application, ticket_uuid=None, custom_answers=None):
    prompt = (
        ANSWERS_PROMPT
        if custom_answers
        else TICKET_PROMPTS.get(application, DEFAULT_PROMPT)
    )
    fields = [
        ("Opened By", user.mention),
        ("Status", WAITING_FOR_STAFF),
        ("Label", NOT_ASSIGNED),
    ]
    for response in (custom_answers or [])[:5]:
        fields.append(
            (
                str(response.get("question") or "Question"),
                str(response.get("answer") or "Not provided"),
                False,
            )
        )
    if ticket_uuid:
        fields.append(("Ticket ID", f"`{ticket_uuid}`", False))
    return build(
        f"{application} Ticket",
        prompt,
        fields=fields,
        footer="Ticket",
        thumbnail=icon_url(user),
    )


def ticket_claimed_dm(guild, channel, staff, bot_user=None):
    return member_notice(
        guild,
        "Ticket Under Review",
        f"**{staff.display_name}** is now handling your ticket {channel.mention}.",
        footer="Reply inside the ticket channel",
    )


def ticket_closed_dm(
    guild, channel, moderator, reason, transcript_attached, bot_user=None
):
    return member_notice(
        guild,
        "Ticket Closed",
        f"Your ticket **#{channel.name}** was closed.",
        color=NEUTRAL,
        fields=(
            ("Closed By", moderator.display_name),
            ("Transcript", "Attached" if transcript_attached else "Not available"),
            ("Reason", reason or "No reason given", False),
        ),
        footer="Open a new ticket if you need more help",
    )


def ticket_closed(moderator, reason="No reason provided", applicant=None):
    fields = [("Closed By", moderator.mention)]
    if applicant:
        fields.append(("Member", applicant.mention))
    fields.append(("Reason", reason, False))
    return build(
        "Ticket Closed",
        "This channel is archived. Staff can reopen it, save a transcript or delete it.",
        color=NEUTRAL,
        fields=fields,
        footer="Archived",
        thumbnail=icon_url(applicant or moderator),
    )


def ticket_reopened(applicant=None):
    description = (
        f"{applicant.mention} can write in this channel again."
        if applicant
        else "This ticket is open again."
    )
    return build("Ticket Reopened", description, color=SUCCESS, footer="Ticket")
