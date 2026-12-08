import io
import json
import platform
import time
from datetime import datetime, timedelta

import aiosqlite
import discord
import pytz
from discord import app_commands
from discord.ext import commands, tasks

import config
from utils.embeds import DANGER, PRIMARY, SUCCESS, WARNING, build, duration
from utils.embeds import error as error_embed
from utils.logger import emit, log_exception, log_performance, redact
from utils.metrics import (
    metric_count,
    metric_top,
    process_stats,
    record_event,
    set_gauge,
)
from utils.monitoring import (
    collect_database_metrics,
    monitoring_history,
    persist_monitoring_sample,
)
from utils.permissions import can_setup

ERROR_COLUMNS = (
    "reference",
    "category",
    "error_type",
    "message",
    "context",
    "guild_id",
    "channel_id",
    "user_id",
    "occurrence_count",
    "first_seen",
    "last_seen",
    "fingerprint",
    "traceback",
)
ERROR_SELECT = f"SELECT {', '.join(ERROR_COLUMNS)} FROM error_events"
WORKERS = (
    ("Ticket inactivity", "Inactivity", "check_inactivity"),
    ("Ticket escalations", "Escalations", "audit_escalations"),
    ("Governance maintenance", "Governance", "maintain_workflows"),
    ("Activity flush", "ModerationWarnings", "flush_activity"),
    ("Runtime telemetry", "Diagnostics", "monitor_runtime"),
    ("Worker watchdog", "Diagnostics", "watch_workers"),
)
STATUS_COLORS = {"Healthy": SUCCESS, "Degraded": WARNING, "Critical": DANGER}
CHANNEL_KEYS = (
    "TICKET_CATEGORY_ID",
    "TICKET_PANEL_CHANNEL_ID",
    "TICKET_ARCHIVE_CATEGORY_ID",
    "LOG_CHANNEL_ID",
)
CHANNEL_PERMISSIONS = (
    "view_channel",
    "send_messages",
    "embed_links",
    "attach_files",
    "read_message_history",
)
GUILD_PERMISSIONS = (
    "manage_channels",
    "manage_roles",
    "manage_guild",
    "moderate_members",
    "ban_members",
    "kick_members",
)


def clean_label(value):
    return value.replace("_", " ").title()


def numbered(items, empty="None"):
    text = "\n".join(f"{index}. {item}" for index, item in enumerate(items, 1))
    return text[:1024] or empty


def error_lines(records):
    text = "\n".join(
        f"`{item['reference']}` {item['category']}/{item['error_type']} {item['occurrence_count']}x"
        for item in records
    )
    return text[:1024] or "None"


class Diagnostics(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.started_at = getattr(bot, "started_at_monotonic", None) or time.monotonic()
        bot.started_at_monotonic = self.started_at
        self.reported_worker_failures = set()
        self.last_tick = time.monotonic()
        self.last_persist = 0.0
        self.last_console = 0.0
        self.last_health_state = None
        self.event_loop_lag_ms = 0.0
        self.latest_snapshot = None
        self.watch_workers.add_exception_type(aiosqlite.Error)
        self.monitor_runtime.add_exception_type(Exception)
        self.watch_workers.start()
        self.monitor_runtime.start()

    def cog_unload(self):
        self.watch_workers.cancel()
        self.monitor_runtime.cancel()

    async def database_health(self, guild_id=None, deep=False):
        started = time.perf_counter()
        scope = "" if guild_id is None else " AND guild_id=?"
        params = () if guild_id is None else (int(guild_id),)
        cutoff = (datetime.now(pytz.utc) - timedelta(hours=24)).isoformat()
        try:
            async with aiosqlite.connect(config.DATABASE) as database:
                cursor = await database.execute(
                    "PRAGMA integrity_check" if deep else "PRAGMA quick_check"
                )
                integrity = (await cursor.fetchone())[0]
                cursor = await database.execute(
                    f"SELECT COUNT(*) FROM tickets WHERE status='open'{scope}", params
                )
                open_tickets = (await cursor.fetchone())[0]
                cursor = await database.execute(
                    "SELECT COALESCE(SUM(occurrence_count), 0) FROM error_events "
                    f"WHERE last_seen>=?{scope}",
                    (cutoff, *params),
                )
                errors_24h = (await cursor.fetchone())[0]
            latency = log_performance(
                "database.health", started, threshold_ms=250, guild=guild_id
            )
            return {
                "ok": integrity == "ok",
                "integrity": integrity,
                "latency_ms": latency,
                "open_tickets": open_tickets,
                "errors_24h": errors_24h,
            }
        except Exception as error:
            reference = log_exception("DATABASE", error, context="Database health check")
            return {
                "ok": False,
                "integrity": reference,
                "latency_ms": 0.0,
                "open_tickets": 0,
                "errors_24h": 1,
            }

    async def recent_errors(self, guild_id=None, limit=5, full=False):
        scope = "" if guild_id is None else " WHERE guild_id=?"
        params = (limit,) if guild_id is None else (int(guild_id), limit)
        async with aiosqlite.connect(config.DATABASE) as database:
            cursor = await database.execute(
                f"{ERROR_SELECT}{scope} ORDER BY last_seen DESC LIMIT ?", params
            )
            rows = await cursor.fetchall()
        records = [dict(zip(ERROR_COLUMNS, row, strict=True)) for row in rows]
        if not full:
            for record in records:
                record.pop("fingerprint")
                record.pop("traceback")
        return records

    async def find_error(self, reference, guild_id):
        async with aiosqlite.connect(config.DATABASE) as database:
            cursor = await database.execute(
                f"{ERROR_SELECT} WHERE UPPER(reference)=UPPER(?) AND guild_id=?",
                (reference.strip(), int(guild_id)),
            )
            row = await cursor.fetchone()
        return dict(zip(ERROR_COLUMNS, row, strict=True)) if row else None

    def workers(self):
        results = []
        for label, cog_name, attribute in WORKERS:
            cog = self.bot.get_cog(cog_name)
            worker = getattr(cog, attribute, None) if cog else None
            if worker is None:
                status = "Missing"
            elif worker.failed():
                status = "Failed"
            elif worker.is_running():
                status = "Running"
            else:
                status = "Stopped"
            results.append({"name": label, "status": status})
        return results

    def server_checks(self, guild_id=None):
        results = []
        configured = (
            config.GUILDS.items()
            if guild_id is None
            else ((guild_id, config.GUILDS.get(guild_id)),)
        )
        for checked_id, settings in configured:
            if settings is None:
                results.append(
                    {"server": str(checked_id), "issues": ["Setup is incomplete"], "warnings": []}
                )
                continue
            guild = self.bot.get_guild(checked_id)
            name = settings.get("NAME", str(checked_id))
            if guild is None:
                results.append(
                    {"server": name, "issues": ["Bot is not connected"], "warnings": []}
                )
                continue
            issues = []
            warnings = []
            if not settings.get("SETUP_COMPLETE"):
                issues.append("Setup is incomplete")
            for key in CHANNEL_KEYS:
                if guild.get_channel(settings[key]) is None:
                    issues.append(f"Missing {clean_label(key)}")
            role_ids = set(settings["OWNER_ROLES"]) | {
                settings["MOD_ROLE"],
                settings["TRIAL_MOD_ROLE"],
            }
            missing_roles = sorted(
                role_id for role_id in role_ids if guild.get_role(role_id) is None
            )
            if len(missing_roles) == len(role_ids):
                issues.append("No configured staff role exists")
            elif missing_roles:
                warnings.append(
                    "Unknown staff role IDs: " + ", ".join(str(item) for item in missing_roles)
                )
            if guild.me:
                panel = guild.get_channel(settings["TICKET_PANEL_CHANNEL_ID"])
                permissions = (
                    panel.permissions_for(guild.me) if panel else guild.me.guild_permissions
                )
                for permission in CHANNEL_PERMISSIONS:
                    if not getattr(permissions, permission, False):
                        issues.append(f"Missing {clean_label(permission)} permission")
                for permission in GUILD_PERMISSIONS:
                    if not getattr(guild.me.guild_permissions, permission, False):
                        issues.append(f"Missing {clean_label(permission)} permission")
            results.append({"server": guild.name, "issues": issues, "warnings": warnings})
        return results

    async def collect_snapshot(self, guild_id=None):
        system = process_stats()
        database = await collect_database_metrics(guild_id)
        gateway_latency_ms = max(0.0, self.bot.latency * 1000)
        guilds = (
            list(self.bot.guilds)
            if guild_id is None
            else [guild for guild in (self.bot.get_guild(int(guild_id)),) if guild]
        )
        workers = self.workers()
        running = sum(1 for worker in workers if worker["status"] == "Running")
        issues = []
        warnings = []
        if workers and running != len(workers):
            issues.append(f"Background workers {running}/{len(workers)} running")
        checks = (
            (
                "Discord latency",
                gateway_latency_ms,
                config.MONITOR_GATEWAY_WARNING_MS,
                config.MONITOR_GATEWAY_CRITICAL_MS,
                "{:.0f} ms",
            ),
            (
                "Database latency",
                database["db_latency_ms"],
                config.MONITOR_DB_WARNING_MS,
                config.MONITOR_DB_CRITICAL_MS,
                "{:.1f} ms",
            ),
            (
                "Event loop lag",
                self.event_loop_lag_ms,
                config.MONITOR_EVENT_LOOP_WARNING_MS,
                config.MONITOR_EVENT_LOOP_CRITICAL_MS,
                "{:.1f} ms",
            ),
            ("Process CPU", system["cpu_percent"], config.MONITOR_CPU_WARNING_PERCENT, None, "{:.1f}%"),
            ("Process memory", system["memory_mb"], config.MONITOR_MEMORY_WARNING_MB, None, "{:.0f} MB"),
            ("Errors in the last hour", database["errors_1h"], config.MONITOR_ERROR_SPIKE_COUNT, None, "{}"),
        )
        for label, value, warning, critical, template in checks:
            text = f"{label} {template.format(value)}"
            if critical is not None and value >= critical:
                issues.append(text)
            elif value >= warning:
                warnings.append(text)
        snapshot = {
            "status": "Critical" if issues else "Degraded" if warnings else "Healthy",
            "issues": issues,
            "warnings": warnings,
            "uptime_seconds": time.monotonic() - self.started_at,
            "uptime": duration(time.monotonic() - self.started_at),
            "gateway_latency_ms": gateway_latency_ms,
            "event_loop_lag_ms": self.event_loop_lag_ms,
            "process_cpu_percent": system["cpu_percent"],
            "process_memory_mb": system["memory_mb"],
            "load_1m": system["load_1m"],
            "load_5m": system["load_5m"],
            "guild_count": len(guilds),
            "member_count": sum(guild.member_count or 0 for guild in guilds),
            "commands_1h": int(metric_count("command.slash", 3600, guild_id)),
            "interactions_1h": int(metric_count("interaction.total", 3600, guild_id)),
            "messages_1h": int(metric_count("message.total", 3600, guild_id)),
            "command_failures_1h": int(metric_count("command.failed", 3600, guild_id)),
            "top_commands": [
                {"name": name.removeprefix("command.name."), "count": int(value)}
                for name, value in metric_top("command.name.", 3600, guild_id, limit=5)
            ],
            "dm_failures_24h": int(metric_count("dm.failed", 86400, guild_id)),
            "dm_success_24h": int(metric_count("dm.success", 86400, guild_id)),
            "reconnects": int(metric_count("gateway.resumed")),
            "workers_running": running,
            "workers_total": len(workers),
            **database,
        }
        self.latest_snapshot = snapshot
        for name, value in (
            ("gateway.latency_ms", gateway_latency_ms),
            ("database.latency_ms", database["db_latency_ms"]),
            ("event_loop.lag_ms", self.event_loop_lag_ms),
            ("tickets.open", database["open_tickets"]),
            ("errors.1h", database["errors_1h"]),
        ):
            set_gauge(name, value)
        return snapshot

    async def snapshot(self, guild_id=None, deep=False):
        database = await self.database_health(guild_id, deep=deep)
        servers = self.server_checks(guild_id)
        live = await self.collect_snapshot(guild_id)
        issues = []
        warnings = []
        if not database["ok"]:
            issues.append(f"Database integrity: {database['integrity']}")
        for server in servers:
            issues.extend(f"{server['server']}: {item}" for item in server["issues"])
            warnings.extend(f"{server['server']}: {item}" for item in server["warnings"])
        issues.extend(item for item in live["issues"] if item not in issues)
        warnings.extend(item for item in live["warnings"] if item not in warnings)
        return {
            "status": "Healthy" if not issues else "Attention Required",
            "issues": issues,
            "warnings": warnings,
            "database": database,
            "workers": self.workers(),
            "servers": servers,
            "recent_errors": live["recent_errors"],
            "discord_latency_ms": live["gateway_latency_ms"],
            "uptime": live["uptime"],
            "live": live,
        }

    def report_health_change(self, snapshot):
        status = snapshot["status"]
        if self.last_health_state is None:
            self.last_health_state = status
            return
        if status == self.last_health_state:
            return
        previous, self.last_health_state = self.last_health_state, status
        detail = "; ".join(snapshot["issues"] + snapshot["warnings"]) or "all signals recovered"
        emit(
            "SUCCESS" if status == "Healthy" else "WARNING",
            "HEALTH",
            f"Runtime health changed | {previous} -> {status} | {detail}",
        )
        record_event("health.state_change")

    @tasks.loop(seconds=60)
    async def monitor_runtime(self):
        now = time.monotonic()
        self.event_loop_lag_ms = max(0.0, (now - self.last_tick - 60.0) * 1000)
        self.last_tick = now
        try:
            snapshot = await self.collect_snapshot()
            self.report_health_change(snapshot)
            if now - self.last_persist >= config.MONITOR_PERSIST_MINUTES * 60:
                await persist_monitoring_sample(snapshot)
                self.last_persist = now
            if now - self.last_console >= config.MONITOR_CONSOLE_MINUTES * 60:
                self.last_console = now
                emit(
                    "INFO",
                    "HEALTH",
                    (
                        f"Runtime snapshot | status={snapshot['status']} | "
                        f"uptime={snapshot['uptime']} | "
                        f"gateway={snapshot['gateway_latency_ms']:.0f}ms | "
                        f"db={snapshot['db_latency_ms']:.1f}ms | "
                        f"loop={snapshot['event_loop_lag_ms']:.1f}ms | "
                        f"cpu={snapshot['process_cpu_percent']:.1f}% | "
                        f"ram={snapshot['process_memory_mb']:.0f}MB | "
                        f"commands_1h={snapshot['commands_1h']} | "
                        f"errors_1h={snapshot['errors_1h']} | "
                        f"workers={snapshot['workers_running']}/{snapshot['workers_total']}"
                    ),
                )
        except Exception as error:
            log_exception("MONITORING", error, context="Runtime sample failed")

    @monitor_runtime.before_loop
    async def before_monitor_runtime(self):
        await self.bot.wait_until_ready()
        self.last_tick = time.monotonic()

    @monitor_runtime.error
    async def monitor_runtime_error(self, error):
        log_exception("MONITORING", error, context="Runtime telemetry worker stopped")

    @tasks.loop(minutes=1)
    async def watch_workers(self):
        for worker in self.workers():
            name = worker["name"]
            if name == "Worker watchdog":
                continue
            if worker["status"] == "Running":
                self.reported_worker_failures.discard(name)
            elif name not in self.reported_worker_failures:
                self.reported_worker_failures.add(name)
                log_exception(
                    "WORKER",
                    RuntimeError(f"{name} is {worker['status'].lower()}"),
                    context="Background worker watchdog",
                )

    @watch_workers.before_loop
    async def before_watch_workers(self):
        await self.bot.wait_until_ready()

    @watch_workers.error
    async def watch_workers_error(self, error):
        log_exception("WORKER", error, context="Worker watchdog stopped")

    async def require_owner(self, interaction):
        if (
            interaction.guild is not None
            and interaction.guild.id in config.GUILDS
            and can_setup(interaction.user)
        ):
            return True
        await interaction.response.send_message(
            embed=error_embed("Only server owners can use diagnostics."), ephemeral=True
        )
        return False

    @app_commands.command(name="healthz", description="Show the bot health overview")
    async def healthz(self, interaction: discord.Interaction):
        if not await self.require_owner(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        report = await self.snapshot(interaction.guild.id)
        live = report["live"]
        database = report["database"]
        running = sum(1 for worker in report["workers"] if worker["status"] == "Running")
        signals = report["issues"] + report["warnings"]
        embed = build(
            "System Health",
            f"Status: **{report['status']}**",
            color=SUCCESS if report["status"] == "Healthy" else WARNING,
            fields=(
                ("Uptime", report["uptime"]),
                ("Discord", f"{report['discord_latency_ms']:.0f} ms"),
                ("Database", f"{database['latency_ms']:.1f} ms"),
                ("Open Tickets", str(database["open_tickets"])),
                ("Workers", f"{running}/{len(report['workers'])} running"),
                ("Errors 24h", str(database["errors_24h"])),
                (
                    "Traffic 1h",
                    f"{live['commands_1h']} commands, {live['interactions_1h']} interactions, "
                    f"{live['command_failures_1h']} failures",
                    False,
                ),
                (
                    "Process",
                    f"CPU {live['process_cpu_percent']:.1f}%, RAM {live['process_memory_mb']:.0f} MB, "
                    f"loop lag {live['event_loop_lag_ms']:.0f} ms",
                    False,
                ),
                (
                    "Latest Error",
                    report["recent_errors"][0]["reference"] if report["recent_errors"] else "None",
                ),
                ("Active Signals", "\n".join(signals)[:1024] or "None", False),
            ),
            footer="Diagnostics",
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="debugz", description="Run a full system diagnostic")
    async def debugz(self, interaction: discord.Interaction):
        if not await self.require_owner(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        report = await self.snapshot(interaction.guild.id, deep=True)
        live = report["live"]
        history = await monitoring_history(24)
        servers = "\n".join(
            f"{server['server']}: {'Ready' if not server['issues'] else str(len(server['issues'])) + ' issues'}"
            for server in report["servers"]
        )
        moderation = "\n".join(
            f"{item['action']}: {item['count']}" for item in live["infraction_types_24h"]
        )
        embed = build(
            "System Diagnostic",
            f"Result: **{report['status']}** with {len(report['issues'])} issues",
            color=SUCCESS if not report["issues"] else WARNING,
            fields=(
                ("Issues", numbered(report["issues"]), False),
                ("Warnings", numbered(report["warnings"]), False),
                (
                    "Workers",
                    "\n".join(f"{item['name']}: {item['status']}" for item in report["workers"]),
                    False,
                ),
                ("Servers", servers[:1024] or "None configured", False),
                ("Recent Errors", error_lines(report["recent_errors"]), False),
                (
                    "Runtime",
                    f"Gateway {live['gateway_latency_ms']:.0f} ms\n"
                    f"Database {live['db_latency_ms']:.1f} ms\n"
                    f"Loop lag {live['event_loop_lag_ms']:.1f} ms\n"
                    f"CPU {live['process_cpu_percent']:.1f}%\n"
                    f"RAM {live['process_memory_mb']:.0f} MB",
                ),
                (
                    "Traffic 1h",
                    f"Commands {live['commands_1h']}\n"
                    f"Interactions {live['interactions_1h']}\n"
                    f"Messages {live['messages_1h']}\n"
                    f"Failures {live['command_failures_1h']}",
                ),
                (
                    "Tickets 24h",
                    f"Open {live['open_tickets']} ({live['claimed_tickets']} claimed)\n"
                    f"Waiting on staff {live['waiting_staff']}\n"
                    f"Created {live['tickets_created_24h']}\n"
                    f"Closed {live['tickets_closed_24h']}",
                ),
                (
                    "Moderation 24h",
                    f"{live['infractions_24h']} infractions\n{moderation}"[:1024],
                ),
                (
                    "Delivery 24h",
                    f"DM sent {live['dm_success_24h']}\nDM failed {live['dm_failures_24h']}",
                ),
                (
                    "Performance 24h",
                    f"Slow operations {live['slow_operations_24h']}\n"
                    f"Slowest {live['slowest_ms_24h']:.0f} ms",
                ),
                (
                    "24h Trend",
                    f"Gateway avg/max {history['gateway_avg_ms']:.0f}/{history['gateway_max_ms']:.0f} ms\n"
                    f"Database avg/max {history['db_avg_ms']:.1f}/{history['db_max_ms']:.1f} ms\n"
                    f"CPU avg/max {history['cpu_avg_percent']:.1f}/{history['cpu_max_percent']:.1f}%\n"
                    f"RAM avg/max {history['memory_avg_mb']:.0f}/{history['memory_max_mb']:.0f} MB\n"
                    f"{history['samples']} samples",
                    False,
                ),
            ),
            footer="Diagnostics | /debugerror shows one error reference",
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="debugerror", description="Show one stored error reference")
    @app_commands.describe(reference="Reference such as ERR-A31F9C20")
    async def debugerror(self, interaction: discord.Interaction, reference: str):
        if not await self.require_owner(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        record = await self.find_error(reference, interaction.guild.id)
        if not record:
            await interaction.followup.send(
                embed=error_embed("No stored error matches that reference."), ephemeral=True
            )
            return
        embed = build(
            f"Error {record['reference']}",
            f"**{record['category']} / {record['error_type']}**",
            color=DANGER,
            fields=(
                ("Message", redact(record["message"])[:1024] or "Unavailable", False),
                ("Context", redact(record["context"])[:1024] or "None", False),
                ("Occurrences", str(record["occurrence_count"])),
                ("First Seen", record["first_seen"]),
                ("Last Seen", record["last_seen"]),
                (
                    "Location",
                    f"Server {record['guild_id'] or 'Unknown'}\n"
                    f"Channel {record['channel_id'] or 'Unknown'}\n"
                    f"User {record['user_id'] or 'Unknown'}",
                    False,
                ),
            ),
            footer=f"Diagnostics | Fingerprint {record['fingerprint']}",
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="debugexport", description="Export a sanitized diagnostic report")
    async def debugexport(self, interaction: discord.Interaction):
        if not await self.require_owner(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        started = time.perf_counter()
        report = await self.snapshot(interaction.guild.id, deep=True)
        report["generated_at"] = datetime.now(pytz.utc).isoformat()
        report["runtime"] = {
            "python": platform.python_version(),
            "discord_py": discord.__version__,
        }
        report["loaded_extensions"] = sorted(self.bot.extensions)
        report["error_details"] = await self.recent_errors(
            interaction.guild.id, limit=25, full=True
        )
        payload = redact(json.dumps(report, indent=2, ensure_ascii=False)).encode("utf-8")
        stamp = datetime.now(pytz.utc).strftime("%Y%m%d-%H%M%S")
        file = discord.File(io.BytesIO(payload), filename=f"maja-diagnostics-{stamp}.json")
        elapsed = log_performance(
            "diagnostics.export", started, threshold_ms=1000, guild=interaction.guild
        )
        embed = build(
            "Diagnostic Export",
            "The sanitized report is attached.",
            color=PRIMARY,
            fields=(
                ("Status", report["status"]),
                ("Issues", str(len(report["issues"]))),
                ("Generated In", f"{elapsed:.0f} ms"),
            ),
            footer="Diagnostics | Credentials are redacted",
        )
        await interaction.followup.send(embed=embed, file=file, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Diagnostics(bot))
