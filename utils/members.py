import re

import discord

from utils.logger import log_dm, log_exception

MENTION_PATTERN = re.compile(r"^<@!?(\d+)>$")
OFFLINE_STATUSES = {discord.Status.offline, discord.Status.invisible}


def is_online(member):
    return getattr(member, "status", discord.Status.offline) not in OFFLINE_STATUSES


def parse_user_id(value):
    text = str(value or "").strip()
    match = MENTION_PATTERN.match(text)
    if match:
        return int(match.group(1))
    return int(text) if text.isdigit() else None


def owner_from_topic(channel):
    topic = getattr(channel, "topic", None) or ""
    if "ticket_owner:" not in topic:
        return None
    try:
        return int(topic.split("|")[0].replace("ticket_owner:", "").strip())
    except ValueError:
        return None


async def resolve_member(guild, user_id):
    if guild is None or not user_id:
        return None
    member = guild.get_member(int(user_id))
    if member is not None:
        return member
    try:
        return await guild.fetch_member(int(user_id))
    except discord.HTTPException:
        return None


async def fetch_user(bot, user_id, guild=None):
    try:
        return await bot.fetch_user(int(user_id))
    except discord.HTTPException as error:
        log_exception(
            "DISCORD",
            error,
            guild=guild,
            user=int(user_id),
            context="User lookup failed",
        )
        return None


def _matches(user, term):
    names = {
        str(getattr(user, "name", "")).lower(),
        str(user).lower(),
        str(getattr(user, "display_name", "")).lower(),
        str(getattr(user, "global_name", "") or "").lower(),
    }
    return term in names


async def resolve_user(guild, bot, user_input):
    text = str(user_input or "").strip()
    if not text:
        return None, "", None
    user_id = parse_user_id(text)
    if user_id:
        member = guild.get_member(user_id) if guild else None
        if member:
            return member, member.name, user_id
        fetched = await fetch_user(bot, user_id, guild)
        if fetched:
            return fetched, fetched.name, user_id
        return user_id, str(user_id), user_id
    term = text.lstrip("@").lower()
    matches = [member for member in getattr(guild, "members", []) if _matches(member, term)]
    if len(matches) == 1:
        return matches[0], matches[0].name, matches[0].id
    return None, term, None


async def resolve_banned_user(guild, bot, user_input):
    text = str(user_input or "").strip()
    if not text:
        return None, "", None
    entries = []
    if guild:
        try:
            entries = [entry async for entry in guild.bans()]
        except discord.HTTPException as error:
            log_exception(
                "MODERATION", error, guild=guild, context="Ban list lookup failed"
            )
    user_id = parse_user_id(text)
    if user_id:
        for entry in entries:
            if entry.user.id == user_id:
                return entry.user, entry.user.name, user_id
        fetched = await fetch_user(bot, user_id, guild)
        if fetched:
            return fetched, fetched.name, user_id
        return user_id, str(user_id), user_id
    term = text.lstrip("@").lower()
    for entry in entries:
        if _matches(entry.user, term):
            return entry.user, entry.user.name, entry.user.id
    return None, term, None


async def send_dm(user, embed, subject, file=None, view=None):
    if user is None:
        return "failed"
    kwargs = {"embed": embed}
    if file is not None:
        kwargs["file"] = file
    if view is not None:
        kwargs["view"] = view
    try:
        await user.send(**kwargs)
    except discord.Forbidden:
        log_dm(user, subject, success=False, error_detail="Direct messages disabled")
        return "forbidden"
    except discord.HTTPException as error:
        log_dm(user, subject, success=False, error_detail=str(error))
        log_exception(
            "DM", error, guild=getattr(user, "guild", None), user=user, context=subject
        )
        return "failed"
    log_dm(user, subject, success=True)
    return "sent"
