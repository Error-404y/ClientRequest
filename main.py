import asyncio
import fcntl
import logging
import os
import sys
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from utils.bot_access import AccessCommandTree
from utils.database import setup_database
from utils.embeds import error as error_embed
from utils.logger import emit, log_exception, log_interaction, setup_logs
from utils.metrics import record_event
from utils.ticket_database import count_open_tickets

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

EXTENSIONS = (
    "cogs.bot_access",
    "cogs.onboarding",
    "cogs.tickets",
    "cogs.transcript",
    "cogs.inactivity",
    "cogs.escalations",
    "cogs.availability",
    "cogs.updates",
    "cogs.stats",
    "cogs.moderation",
    "cogs.moderation_warnings",
    "cogs.moderation_history",
    "cogs.automod",
    "cogs.governance",
    "cogs.afk",
    "cogs.diagnostics",
)
SYNC_DELAYS = (0, 2, 5)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True
intents.auto_moderation_configuration = True
intents.auto_moderation_execution = True

bot = commands.AutoShardedBot(
    command_prefix=commands.when_mentioned,
    intents=intents,
    help_command=None,
    tree_cls=AccessCommandTree,
)
bot.started_at_monotonic = time.monotonic()
bot.slash_command_count = 0
bot.startup_reported = False


def acquire_instance_lock():
    lock_path = config.BASE_DIR / ".maja.lock"
    lock_handle = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        lock_handle.close()
        raise RuntimeError(
            f"Another {config.BOT_NAME} instance is already running from this folder."
        ) from error
    lock_handle.seek(0)
    lock_handle.truncate()
    lock_handle.write(str(os.getpid()))
    lock_handle.flush()
    bot.instance_lock = lock_handle


def handle_async_exception(loop, context):
    error = context.get("exception") or RuntimeError(
        context.get("message", "Unknown asynchronous error")
    )
    log_exception("BACKGROUND", error, context="Unhandled background task failure")


def context_of(values):
    guild = channel = user = None
    for value in values:
        if guild is None:
            guild = value if isinstance(value, discord.Guild) else getattr(value, "guild", None)
        if channel is None:
            channel = (
                value
                if isinstance(value, (discord.abc.GuildChannel, discord.Thread))
                else getattr(value, "channel", None)
            )
        if user is None:
            user = getattr(value, "author", None) or getattr(value, "user", None)
    return guild, channel, user


async def respond(interaction, embed):
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.HTTPException as error:
        log_exception(
            "APPLICATION",
            error,
            guild=interaction.guild,
            channel=interaction.channel,
            user=interaction.user,
            context="Error response could not be delivered",
        )


async def load_extensions():
    failed = []
    for extension in EXTENSIONS:
        try:
            await bot.load_extension(extension)
        except Exception as error:
            failed.append(extension)
            log_exception("STARTUP", error, context=f"Extension failed to load: {extension}")
    if failed:
        raise RuntimeError("Extensions failed to load: " + ", ".join(failed))
    emit("SUCCESS", "STARTUP", f"Modules loaded | count={len(bot.extensions)}")


async def sync_commands():
    last_error = None
    for attempt, delay in enumerate(SYNC_DELAYS, 1):
        if delay:
            await asyncio.sleep(delay)
        try:
            synced = await bot.tree.sync()
        except Exception as error:
            last_error = error
            log_exception("APPLICATION", error, context=f"Command sync attempt {attempt} failed")
            continue
        bot.slash_command_count = sum(
            1
            for command in bot.tree.walk_commands()
            if not isinstance(command, app_commands.Group)
        )
        emit(
            "SUCCESS",
            "STARTUP",
            f"Slash commands synced | commands={bot.slash_command_count} | top_level={len(synced)}",
        )
        return
    raise RuntimeError("Slash commands could not be synced") from last_error


@tasks.loop(minutes=5)
async def refresh_presence():
    try:
        open_tickets = await count_open_tickets()
        if open_tickets == 0:
            name = "for new tickets"
        elif open_tickets == 1:
            name = "1 open ticket"
        else:
            name = f"{open_tickets} open tickets"
        await bot.change_presence(
            activity=discord.Activity(type=discord.ActivityType.watching, name=name)
        )
    except Exception as error:
        log_exception("DISCORD", error, context="Presence refresh failed")


@refresh_presence.before_loop
async def before_refresh_presence():
    await bot.wait_until_ready()


@bot.event
async def setup_hook():
    setup_logs()
    asyncio.get_running_loop().set_exception_handler(handle_async_exception)
    emit("INFO", "STARTUP", f"Starting {config.BOT_NAME}")
    await setup_database()
    await load_extensions()
    await sync_commands()
    refresh_presence.start()


@bot.event
async def on_ready():
    record_event("gateway.ready")
    if bot.startup_reported:
        emit("SUCCESS", "GATEWAY", "Discord gateway connection established")
        return
    bot.startup_reported = True
    diagnostics = bot.get_cog("Diagnostics")
    workers = diagnostics.workers() if diagnostics else []
    running = sum(1 for worker in workers if worker["status"] == "Running")
    database = (
        await diagnostics.database_health()
        if diagnostics
        else {"ok": False, "open_tickets": 0, "errors_24h": 0}
    )
    configured = sum(
        1 for settings in config.GUILDS.values() if settings.get("SETUP_COMPLETE")
    )
    ready = (
        database["ok"]
        and running == len(workers)
        and len(bot.extensions) == len(EXTENSIONS)
        and bot.slash_command_count > 0
    )
    emit(
        "SUCCESS" if ready else "WARNING",
        "STARTUP",
        f"{config.BOT_NAME} is {'ready' if ready else 'running with issues'}",
    )
    emit(
        "INFO",
        "STARTUP",
        f"Servers | connected={len(bot.guilds)} | configured={configured} | "
        f"shards={len(bot.shards) or 1}",
    )
    emit(
        "INFO",
        "STARTUP",
        f"Modules | loaded={len(bot.extensions)}/{len(EXTENSIONS)} | "
        f"workers={running}/{len(workers)} | commands={bot.slash_command_count}",
    )
    emit(
        "INFO",
        "STARTUP",
        f"Database | {'healthy' if database['ok'] else 'attention required'} | "
        f"open_tickets={database['open_tickets']} | errors_24h={database['errors_24h']}",
    )
    emit("INFO", "STARTUP", f"Gateway latency | {round(bot.latency * 1000)} ms")


@bot.event
async def on_disconnect():
    record_event("gateway.disconnect")
    emit("WARNING", "GATEWAY", "Discord gateway connection interrupted")


@bot.event
async def on_resumed():
    record_event("gateway.resumed")
    emit("SUCCESS", "GATEWAY", "Discord gateway session resumed")


@bot.event
async def on_message(message):
    record_event("message.total", guild_id=message.guild.id if message.guild else None)


@bot.event
async def on_interaction(interaction: discord.Interaction):
    record_event("interaction.total", guild_id=interaction.guild_id)
    if interaction.type is not discord.InteractionType.application_command:
        return
    name = str((interaction.data or {}).get("name", "unknown"))
    record_event("command.slash", guild_id=interaction.guild_id)
    record_event(f"command.name.{name.casefold()}", guild_id=interaction.guild_id)
    log_interaction(interaction.user, f"/{name}", interaction.channel, details="Slash command")


@bot.event
async def on_error(event_method, *args, **kwargs):
    error = sys.exc_info()[1] or RuntimeError(f"Unknown failure in {event_method}")
    guild, channel, user = context_of((*args, *kwargs.values()))
    log_exception(
        "EVENT",
        error,
        guild=guild,
        channel=channel,
        user=user,
        context=f"Discord event: {event_method}",
    )


@bot.tree.error
async def on_app_command_error(interaction, error):
    if isinstance(error, app_commands.CheckFailure):
        if not interaction.response.is_done():
            await respond(interaction, error_embed("You cannot use this command."))
        return
    record_event("command.failed", guild_id=interaction.guild_id)
    command = getattr(interaction.command, "qualified_name", None) or "unknown"
    reference = log_exception(
        "APPLICATION",
        getattr(error, "original", error),
        guild=interaction.guild,
        channel=interaction.channel,
        user=interaction.user,
        context=f"Slash command: {command}",
    )
    await respond(
        interaction, error_embed(f"The command failed. Error reference: `{reference}`")
    )


if __name__ == "__main__":
    if not config.TOKEN:
        raise RuntimeError("DISCORD_TOKEN is missing from the environment or .env file")
    acquire_instance_lock()
    os.makedirs(config.TRANSCRIPT_FOLDER, exist_ok=True)
    os.makedirs(config.LOG_FOLDER, exist_ok=True)
    bot.run(config.TOKEN, log_level=logging.WARNING)
