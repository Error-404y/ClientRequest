import asyncio
import json
import os
import shutil
import uuid as uuid_lib
from datetime import datetime, timedelta
from pathlib import Path

import aiosqlite
import pytz

import config
from utils.logger import log_db, log_exception


async def setup_database():

    async with aiosqlite.connect(config.DATABASE) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA synchronous=NORMAL")
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY)"
        )
        cursor = await db.execute(
            "SELECT 1 FROM schema_migrations WHERE name='uuid_repair_v1'"
        )
        repair_uuids = await cursor.fetchone() is None
        await db.execute(
            "CREATE TABLE IF NOT EXISTS bot_bans (user_id INTEGER PRIMARY KEY, banned_by INTEGER NOT NULL, created_at TEXT NOT NULL)"
        )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER,
                guild_id INTEGER,
                user_id INTEGER,
                application TEXT,
                status TEXT,
                created_at TEXT,
                closed_at TEXT,
                uuid TEXT
            )
        """)

        cursor = await db.execute("PRAGMA table_info(tickets)")

        columns = [row[1] for row in await cursor.fetchall()]

        if "claimed_by" not in columns:
            await db.execute("""
                ALTER TABLE tickets
                ADD COLUMN claimed_by INTEGER DEFAULT NULL
            """)

        if "close_reason" not in columns:
            await db.execute("""
                ALTER TABLE tickets
                ADD COLUMN close_reason TEXT DEFAULT NULL
            """)

        if "warned_inactive" not in columns:
            await db.execute("""
                ALTER TABLE tickets
                ADD COLUMN warned_inactive INTEGER DEFAULT 0
            """)

        if "warned_at" not in columns:
            await db.execute(
                "ALTER TABLE tickets ADD COLUMN warned_at TEXT DEFAULT NULL"
            )

        if "priority" not in columns:
            await db.execute("""
                ALTER TABLE tickets
                ADD COLUMN priority TEXT DEFAULT 'Medium'
            """)

        if "label" not in columns:
            await db.execute("ALTER TABLE tickets ADD COLUMN label TEXT DEFAULT NULL")

        if "closed_by" not in columns:
            await db.execute("""
                ALTER TABLE tickets
                ADD COLUMN closed_by INTEGER DEFAULT NULL
            """)

        if "claimed_at" not in columns:
            await db.execute("""
                ALTER TABLE tickets
                ADD COLUMN claimed_at TEXT DEFAULT NULL
            """)

        if "claim_changed_at" not in columns:
            await db.execute(
                "ALTER TABLE tickets ADD COLUMN claim_changed_at TEXT DEFAULT NULL"
            )

        if "control_message_id" not in columns:
            await db.execute(
                "ALTER TABLE tickets ADD COLUMN control_message_id INTEGER DEFAULT NULL"
            )

        if "uuid" not in columns:
            await db.execute("""
                ALTER TABLE tickets
                ADD COLUMN uuid TEXT DEFAULT NULL
            """)

        if "form_response" not in columns:
            await db.execute(
                "ALTER TABLE tickets ADD COLUMN form_response TEXT DEFAULT NULL"
            )

        if "waiting_on" not in columns:
            await db.execute(
                "ALTER TABLE tickets ADD COLUMN waiting_on TEXT NOT NULL DEFAULT 'staff'"
            )

        if "waiting_changed_at" not in columns:
            await db.execute(
                "ALTER TABLE tickets ADD COLUMN waiting_changed_at TEXT DEFAULT NULL"
            )

        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_tickets_user_type_status ON tickets(guild_id, user_id, application, status)"
        )

        repaired_ticket_count = 0
        if repair_uuids:
            cursor = await db.execute("SELECT id, uuid FROM tickets ORDER BY id")
            seen_ticket_uuids = set()
            for row_id, current_uuid in await cursor.fetchall():
                normalized_uuid = str(current_uuid or "").strip()
                if not normalized_uuid or normalized_uuid in seen_ticket_uuids:
                    normalized_uuid = str(uuid_lib.uuid4())
                    while normalized_uuid in seen_ticket_uuids:
                        normalized_uuid = str(uuid_lib.uuid4())
                    await db.execute(
                        "UPDATE tickets SET uuid=? WHERE id=?",
                        (normalized_uuid, row_id),
                    )
                    repaired_ticket_count += 1
                seen_ticket_uuids.add(normalized_uuid)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS infractions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uuid TEXT UNIQUE,
                guild_id INTEGER,
                user_id INTEGER,
                moderator_id INTEGER,
                action_type TEXT,
                reason TEXT,
                timestamp TEXT
            )
        """)

        cursor = await db.execute("PRAGMA table_info(infractions)")

        inf_columns = [row[1] for row in await cursor.fetchall()]

        if "guild_id" not in inf_columns:
            await db.execute("""
                ALTER TABLE infractions
                ADD COLUMN guild_id INTEGER DEFAULT NULL
            """)

        if "uuid" not in inf_columns:
            await db.execute("""
                ALTER TABLE infractions
                ADD COLUMN uuid TEXT DEFAULT NULL
            """)

        repaired_infraction_count = 0
        if repair_uuids:
            cursor = await db.execute(
                "SELECT id, guild_id, uuid FROM infractions ORDER BY id"
            )
            seen_infraction_uuids = set()
            for row_id, guild_id, current_uuid in await cursor.fetchall():
                normalized_uuid = str(current_uuid or "").strip()
                if not normalized_uuid or normalized_uuid in seen_infraction_uuids:
                    normalized_uuid = generate_infraction_uuid(guild_id or 0)
                    while normalized_uuid in seen_infraction_uuids:
                        normalized_uuid = generate_infraction_uuid(guild_id or 0)
                    await db.execute(
                        "UPDATE infractions SET uuid=? WHERE id=?",
                        (normalized_uuid, row_id),
                    )
                    repaired_infraction_count += 1
                seen_infraction_uuids.add(normalized_uuid)
            await db.execute(
                "INSERT INTO schema_migrations(name) VALUES('uuid_repair_v1')"
            )

        cursor = await db.execute("PRAGMA table_info(user_stats)")

        stats_columns = [row[1] for row in await cursor.fetchall()]

        if not stats_columns:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS user_stats (
                    guild_id INTEGER,
                    user_id INTEGER,
                    message_count INTEGER DEFAULT 0,
                    bad_word_count INTEGER DEFAULT 0,
                    last_active TEXT,
                    PRIMARY KEY (guild_id, user_id)
                )
            """)

        elif "guild_id" not in stats_columns:
            await db.execute("""
                ALTER TABLE user_stats
                RENAME TO old_user_stats
            """)

            await db.execute("""
                CREATE TABLE user_stats (
                    guild_id INTEGER,
                    user_id INTEGER,
                    message_count INTEGER DEFAULT 0,
                    bad_word_count INTEGER DEFAULT 0,
                    last_active TEXT,
                    PRIMARY KEY (guild_id, user_id)
                )
            """)

            await db.execute(
                """
                INSERT INTO user_stats (
                    guild_id,
                    user_id,
                    message_count,
                    bad_word_count,
                    last_active
                )
                SELECT
                    ?,
                    user_id,
                    message_count,
                    bad_word_count,
                    last_active
                FROM old_user_stats
            """,
                (0,),
            )

            await db.execute("DROP TABLE old_user_stats")

        cursor = await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_channel_id ON tickets(channel_id)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_uuid ON tickets(uuid)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_tickets_guild_status ON tickets(guild_id, status)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_tickets_guild_user_status ON tickets(guild_id, user_id, status)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_infractions_uuid ON infractions(uuid)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_infractions_guild_user ON infractions(guild_id, user_id)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS ticket_counters (guild_id INTEGER PRIMARY KEY, next_number INTEGER NOT NULL)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS staff_availability (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (guild_id, user_id))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS ticket_panels (guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, message_id INTEGER NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (guild_id, message_id))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS escalation_events (guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, event_key TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (guild_id, channel_id, event_key))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS guild_settings (guild_id INTEGER PRIMARY KEY, name TEXT NOT NULL, ticket_category_id INTEGER NOT NULL DEFAULT 0, ticket_panel_channel_id INTEGER NOT NULL DEFAULT 0, ticket_archive_category_id INTEGER NOT NULL DEFAULT 0, log_channel_id INTEGER NOT NULL DEFAULT 0, owner_role_ids TEXT NOT NULL DEFAULT '[]', mod_role_id INTEGER NOT NULL DEFAULT 0, trial_mod_role_id INTEGER NOT NULL DEFAULT 0, warn_history_role_id INTEGER NOT NULL DEFAULT 0, allowed_ban_user_ids TEXT NOT NULL DEFAULT '[]', ticket_options TEXT NOT NULL DEFAULT '[]', timezone TEXT NOT NULL DEFAULT 'Europe/Athens', setup_complete INTEGER NOT NULL DEFAULT 0, welcome_sent INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS guild_setup_admins (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, added_at TEXT NOT NULL, PRIMARY KEY (guild_id, user_id))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS afk_status (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, reason TEXT NOT NULL, set_at TEXT NOT NULL, PRIMARY KEY (guild_id, user_id))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS ticket_forms (guild_id INTEGER NOT NULL, ticket_type TEXT NOT NULL, questions TEXT NOT NULL, updated_by INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (guild_id, ticket_type))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS approval_rules (guild_id INTEGER NOT NULL, action_type TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0, approver_role_id INTEGER NOT NULL DEFAULT 0, required_approvals INTEGER NOT NULL DEFAULT 1, request_channel_id INTEGER NOT NULL DEFAULT 0, expiry_minutes INTEGER NOT NULL DEFAULT 1440, senior_bypass INTEGER NOT NULL DEFAULT 1, updated_by INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (guild_id, action_type))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS approval_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, request_uuid TEXT UNIQUE NOT NULL, guild_id INTEGER NOT NULL, action_type TEXT NOT NULL, requester_id INTEGER NOT NULL, target_id INTEGER NOT NULL, target_name TEXT NOT NULL, reason TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL, required_approvals INTEGER NOT NULL, request_channel_id INTEGER NOT NULL, request_message_id INTEGER, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, decided_at TEXT, result_uuid TEXT, result_message TEXT)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS approval_votes (request_id INTEGER NOT NULL, approver_id INTEGER NOT NULL, decision TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL, PRIMARY KEY (request_id, approver_id))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS moderation_appeals (id INTEGER PRIMARY KEY AUTOINCREMENT, appeal_uuid TEXT UNIQUE NOT NULL, guild_id INTEGER NOT NULL, appellant_id INTEGER NOT NULL, infraction_uuid TEXT NOT NULL, action_type TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL, staff_response TEXT, reviewer_id INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (guild_id, infraction_uuid, appellant_id, status))"
        )
        guild_settings_cursor = await db.execute("PRAGMA table_info(guild_settings)")
        guild_settings_columns = [
            row[1] for row in await guild_settings_cursor.fetchall()
        ]
        if "auto_assign_tickets" not in guild_settings_columns:
            await db.execute(
                "ALTER TABLE guild_settings ADD COLUMN auto_assign_tickets INTEGER NOT NULL DEFAULT 0"
            )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS error_events (reference TEXT PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL, category TEXT NOT NULL, error_type TEXT NOT NULL, message TEXT NOT NULL, traceback TEXT NOT NULL, context TEXT, guild_id INTEGER, channel_id INTEGER, user_id INTEGER, occurrence_count INTEGER NOT NULL DEFAULT 1, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS performance_events (id INTEGER PRIMARY KEY AUTOINCREMENT, operation TEXT NOT NULL, duration_ms REAL NOT NULL, threshold_ms REAL NOT NULL, guild_id INTEGER, created_at TEXT NOT NULL)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS monitoring_samples (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, gateway_latency_ms REAL NOT NULL, db_latency_ms REAL NOT NULL, event_loop_lag_ms REAL NOT NULL, process_cpu_percent REAL NOT NULL, process_memory_mb REAL NOT NULL, guild_count INTEGER NOT NULL, member_count INTEGER NOT NULL, open_tickets INTEGER NOT NULL, errors_1h INTEGER NOT NULL, errors_24h INTEGER NOT NULL, slow_operations_24h INTEGER NOT NULL, commands_1h INTEGER NOT NULL, interactions_1h INTEGER NOT NULL, command_failures_1h INTEGER NOT NULL, dm_failures_24h INTEGER NOT NULL)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_staff_availability_status ON staff_availability(guild_id, status)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_error_events_last_seen ON error_events(last_seen DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_performance_events_created_at ON performance_events(created_at DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_monitoring_samples_created_at ON monitoring_samples(created_at DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_approval_requests_guild_status ON approval_requests(guild_id, status, created_at DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_appeals_guild_status ON moderation_appeals(guild_id, status, created_at DESC)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_appeals_one_per_infraction ON moderation_appeals(guild_id, infraction_uuid, appellant_id)"
        )
        cursor = await db.execute(
            "SELECT guild_id, name, ticket_category_id, ticket_panel_channel_id, ticket_archive_category_id, log_channel_id, owner_role_ids, mod_role_id, trial_mod_role_id, warn_history_role_id, allowed_ban_user_ids, ticket_options, timezone, setup_complete, welcome_sent, auto_assign_tickets FROM guild_settings"
        )
        admin_cursor = await db.execute(
            "SELECT guild_id, user_id FROM guild_setup_admins ORDER BY user_id"
        )
        setup_admins = {}
        for guild_id, user_id in await admin_cursor.fetchall():
            setup_admins.setdefault(guild_id, []).append(user_id)
        persistent_settings = {}
        for row in await cursor.fetchall():
            persistent_settings[row[0]] = {
                "NAME": row[1],
                "TICKET_CATEGORY_ID": row[2],
                "TICKET_PANEL_CHANNEL_ID": row[3],
                "TICKET_ARCHIVE_CATEGORY_ID": row[4],
                "LOG_CHANNEL_ID": row[5],
                "OWNER_ROLES": json.loads(row[6]),
                "MOD_ROLE": row[7],
                "TRIAL_MOD_ROLE": row[8],
                "WARN_HISTORY_ROLE_ID": row[9],
                "ALLOWED_BAN_USERS": json.loads(row[10]),
                "SETUP_ADMIN_USERS": setup_admins.get(row[0], []),
                "TICKET_OPTIONS": json.loads(row[11]),
                "TIMEZONE": row[12],
                "SETUP_COMPLETE": bool(row[13]),
                "WELCOME_SENT": bool(row[14]),
                "AUTO_ASSIGN_TICKETS": bool(row[15]),
            }
        config.replace_guild_configs(persistent_settings)
        for guild_id in config.GUILDS:
            cursor = await db.execute(
                "SELECT COALESCE(MAX(id), 0) + 1 FROM tickets WHERE guild_id=?",
                (guild_id,),
            )
            suggested = (await cursor.fetchone())[0]
            await db.execute(
                "INSERT INTO ticket_counters(guild_id, next_number) VALUES(?, ?) ON CONFLICT(guild_id) DO UPDATE SET next_number=MAX(ticket_counters.next_number, excluded.next_number)",
                (guild_id, suggested),
            )
        await db.commit()

    log_db(
        "INITIALIZE",
        "database",
        (
            "Verified tables, schema columns, "
            f"repaired {repaired_ticket_count} ticket UUID(s), "
            f"repaired {repaired_infraction_count} infraction UUID(s)"
        ),
    )


async def save_guild_settings(guild_id, settings):
    normalized = config.normalize_guild_config(guild_id, settings)
    now_value = datetime.now(pytz.utc).isoformat()
    async with aiosqlite.connect(config.DATABASE) as db:
        await db.execute(
            "INSERT INTO guild_settings(guild_id, name, ticket_category_id, ticket_panel_channel_id, ticket_archive_category_id, log_channel_id, owner_role_ids, mod_role_id, trial_mod_role_id, warn_history_role_id, allowed_ban_user_ids, ticket_options, timezone, setup_complete, welcome_sent, auto_assign_tickets, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(guild_id) DO UPDATE SET name=excluded.name, ticket_category_id=excluded.ticket_category_id, ticket_panel_channel_id=excluded.ticket_panel_channel_id, ticket_archive_category_id=excluded.ticket_archive_category_id, log_channel_id=excluded.log_channel_id, owner_role_ids=excluded.owner_role_ids, mod_role_id=excluded.mod_role_id, trial_mod_role_id=excluded.trial_mod_role_id, warn_history_role_id=excluded.warn_history_role_id, allowed_ban_user_ids=excluded.allowed_ban_user_ids, ticket_options=excluded.ticket_options, timezone=excluded.timezone, setup_complete=excluded.setup_complete, welcome_sent=excluded.welcome_sent, auto_assign_tickets=excluded.auto_assign_tickets, updated_at=excluded.updated_at",
            (
                int(guild_id),
                normalized["NAME"],
                normalized["TICKET_CATEGORY_ID"],
                normalized["TICKET_PANEL_CHANNEL_ID"],
                normalized["TICKET_ARCHIVE_CATEGORY_ID"],
                normalized["LOG_CHANNEL_ID"],
                json.dumps(normalized["OWNER_ROLES"]),
                normalized["MOD_ROLE"],
                normalized["TRIAL_MOD_ROLE"],
                normalized["WARN_HISTORY_ROLE_ID"],
                json.dumps(normalized["ALLOWED_BAN_USERS"]),
                json.dumps(normalized["TICKET_OPTIONS"]),
                normalized["TIMEZONE"],
                int(normalized["SETUP_COMPLETE"]),
                int(normalized["WELCOME_SENT"]),
                int(normalized["AUTO_ASSIGN_TICKETS"]),
                now_value,
                now_value,
            ),
        )
        await db.execute(
            "INSERT OR IGNORE INTO ticket_counters(guild_id, next_number) VALUES(?, 1)",
            (int(guild_id),),
        )
        await db.execute(
            "DELETE FROM guild_setup_admins WHERE guild_id=?", (int(guild_id),)
        )
        for user_id in normalized["SETUP_ADMIN_USERS"]:
            await db.execute(
                "INSERT INTO guild_setup_admins(guild_id, user_id, added_at) VALUES(?, ?, ?)",
                (int(guild_id), int(user_id), now_value),
            )
        await db.commit()
    return config.register_guild_config(guild_id, normalized)


async def get_guild_settings(guild_id):
    return config.GUILDS.get(int(guild_id))


async def reset_guild_settings(guild_id):
    current = config.GUILDS.get(int(guild_id), {})
    reset_settings = await save_guild_settings(
        guild_id,
        {
            "NAME": current.get("NAME", f"Server {guild_id}"),
            "SETUP_ADMIN_USERS": current.get("SETUP_ADMIN_USERS", []),
            "SETUP_COMPLETE": False,
            "WELCOME_SENT": True,
        },
    )
    async with aiosqlite.connect(config.DATABASE) as db:
        await db.execute(
            "DELETE FROM staff_availability WHERE guild_id=?", (int(guild_id),)
        )
        await db.execute("DELETE FROM ticket_panels WHERE guild_id=?", (int(guild_id),))
        await db.execute(
            "DELETE FROM escalation_events WHERE guild_id=?", (int(guild_id),)
        )
        await db.execute("DELETE FROM ticket_forms WHERE guild_id=?", (int(guild_id),))
        await db.execute(
            "DELETE FROM approval_rules WHERE guild_id=?", (int(guild_id),)
        )
        await db.execute(
            "UPDATE approval_requests SET status='FAILED', result_message='Server configuration was reset' WHERE guild_id=? AND status IN ('PENDING', 'NEEDS_DETAILS', 'APPROVED', 'EXECUTING')",
            (int(guild_id),),
        )
        await db.commit()
    return reset_settings


async def purge_guild_data(guild_id):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "SELECT uuid FROM infractions WHERE guild_id=? AND uuid IS NOT NULL",
            (int(guild_id),),
        )
        infraction_uuids = [row[0] for row in await cursor.fetchall()]
        for statement in (
            "DELETE FROM guild_settings WHERE guild_id=?",
            "DELETE FROM guild_setup_admins WHERE guild_id=?",
            "DELETE FROM staff_availability WHERE guild_id=?",
            "DELETE FROM ticket_panels WHERE guild_id=?",
            "DELETE FROM escalation_events WHERE guild_id=?",
            "DELETE FROM ticket_counters WHERE guild_id=?",
            "DELETE FROM tickets WHERE guild_id=?",
            "DELETE FROM infractions WHERE guild_id=?",
            "DELETE FROM user_stats WHERE guild_id=?",
            "DELETE FROM error_events WHERE guild_id=?",
            "DELETE FROM performance_events WHERE guild_id=?",
            "DELETE FROM afk_status WHERE guild_id=?",
            "DELETE FROM ticket_forms WHERE guild_id=?",
            "DELETE FROM approval_rules WHERE guild_id=?",
            "DELETE FROM approval_votes WHERE request_id IN (SELECT id FROM approval_requests WHERE guild_id=?)",
            "DELETE FROM approval_requests WHERE guild_id=?",
            "DELETE FROM moderation_appeals WHERE guild_id=?",
        ):
            await db.execute(statement, (int(guild_id),))
        await db.commit()
    transcript_directory = os.path.join(config.TRANSCRIPT_FOLDER, str(int(guild_id)))
    if os.path.isdir(transcript_directory):
        await asyncio.to_thread(shutil.rmtree, transcript_directory)
    monitor_directory = os.path.join(config.BASE_DIR, "MonitorUUID")
    for infraction_uuid in infraction_uuids:
        record_path = os.path.join(monitor_directory, f"{infraction_uuid}.txt")
        if os.path.isfile(record_path):
            await asyncio.to_thread(os.remove, record_path)
    config.remove_guild_config(guild_id)


async def add_setup_admin(guild_id, user_id):
    current = dict(
        config.GUILDS.get(int(guild_id)) or config.normalize_guild_config(guild_id)
    )
    admin_users = list(current.get("SETUP_ADMIN_USERS", []))
    if int(user_id) in admin_users:
        return False, current
    admin_users.append(int(user_id))
    current["SETUP_ADMIN_USERS"] = admin_users
    return True, await save_guild_settings(guild_id, current)


async def remove_setup_admin(guild_id, user_id):
    current = dict(
        config.GUILDS.get(int(guild_id)) or config.normalize_guild_config(guild_id)
    )
    admin_users = list(current.get("SETUP_ADMIN_USERS", []))
    if int(user_id) not in admin_users:
        return False, current
    current["SETUP_ADMIN_USERS"] = [
        admin_id for admin_id in admin_users if admin_id != int(user_id)
    ]
    return True, await save_guild_settings(guild_id, current)


def generate_infraction_uuid(guild_id):

    prefix = f"G{guild_id}-"

    return f"{prefix}{uuid_lib.uuid4()}"


async def add_infraction(
    user_id: int,
    moderator_id: int,
    action_type: str,
    reason: str,
    guild_id: int,
    custom_uuid: str | None = None,
) -> str:

    if not guild_id:
        raise ValueError("guild_id is required")

    tz = pytz.timezone(config.get_timezone(guild_id))

    now_str = datetime.now(tz).strftime("%d/%m/%Y - %H:%M")

    infraction_uuid = (
        str(custom_uuid).strip() if custom_uuid else generate_infraction_uuid(guild_id)
    )

    if not infraction_uuid:
        raise RuntimeError("Failed to generate an infraction UUID.")

    async with aiosqlite.connect(config.DATABASE) as db:
        if not custom_uuid:
            while True:
                cursor = await db.execute(
                    """
                    SELECT 1
                    FROM infractions
                    WHERE uuid=?
                    """,
                    (infraction_uuid,),
                )

                exists = await cursor.fetchone()

                if not exists:
                    break

                infraction_uuid = generate_infraction_uuid(guild_id)

        await db.execute(
            """
            INSERT INTO infractions (
                uuid,
                guild_id,
                user_id,
                moderator_id,
                action_type,
                reason,
                timestamp
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
            (
                infraction_uuid,
                guild_id,
                user_id,
                moderator_id,
                action_type,
                reason,
                now_str,
            ),
        )

        await db.commit()

    log_db(
        "INSERT",
        "infractions",
        (
            f"UUID: {infraction_uuid}, "
            f"Guild: {guild_id}, "
            f"User: {user_id}, "
            f"Mod: {moderator_id}, "
            f"Type: {action_type}, "
            f"Reason: {reason}"
        ),
    )

    monitor_dir = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "MonitorUUID"
    )

    os.makedirs(monitor_dir, exist_ok=True)

    log_content = (
        f"Event UUID: {infraction_uuid}\n"
        f"Action: {action_type}\n"
        f"Timestamp: {now_str}\n"
        f"User ID: {user_id}\n"
        f"Moderator ID: {moderator_id}\n"
        f"Reason: {reason}\n"
        f"Guild ID: {guild_id}\n"
    )

    file_path = os.path.join(monitor_dir, f"{infraction_uuid}.txt")

    try:
        await asyncio.to_thread(
            Path(file_path).write_text, log_content, encoding="utf-8"
        )
    except OSError as error:
        log_exception(
            "DATABASE",
            error,
            guild=guild_id,
            user=user_id,
            context=f"Infraction mirror file could not be written for {infraction_uuid}",
        )

    return infraction_uuid


async def get_user_infractions(user_id: int, guild_id: int):

    if not guild_id:
        raise ValueError("guild_id is required")

    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            """
                SELECT
                    id,
                    user_id,
                    moderator_id,
                    action_type,
                    reason,
                    timestamp,
                    guild_id,
                    uuid
                FROM infractions
                WHERE user_id=? AND guild_id=?
                ORDER BY id DESC
        """,
            (user_id, guild_id),
        )

        rows = await cursor.fetchall()

    return [
        {
            "id": row[0],
            "user_id": row[1],
            "moderator_id": row[2],
            "action_type": row[3],
            "reason": row[4],
            "timestamp": row[5],
            "guild_id": row[6],
            "uuid": row[7],
        }
        for row in rows
    ]


async def get_infraction_by_uuid(
    uuid_str: str,
    guild_id: int,
):

    if not uuid_str:
        return None

    uuid_str = str(uuid_str).strip().strip("`").strip()

    if not uuid_str:
        return None

    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            """
            SELECT
                id,
                user_id,
                moderator_id,
                action_type,
                reason,
                timestamp,
                guild_id,
                uuid
            FROM infractions
            WHERE
                guild_id=?
                AND (
                    uuid=?
                    OR substr(uuid, 1, length(?))=?
                    OR substr(uuid, -length(?))=?
                )
            ORDER BY CASE WHEN uuid=? THEN 0 ELSE 1 END, id DESC
            LIMIT 2
        """,
            (
                guild_id,
                uuid_str,
                uuid_str,
                uuid_str,
                uuid_str,
                uuid_str,
                uuid_str,
            ),
        )

        rows = await cursor.fetchall()

    row = next((item for item in rows if item[7] == uuid_str), None)
    if row is None and len(rows) == 1:
        row = rows[0]

    if not row:
        return None

    return {
        "id": row[0],
        "user_id": row[1],
        "moderator_id": row[2],
        "action_type": row[3],
        "reason": row[4],
        "timestamp": row[5],
        "guild_id": row[6],
        "uuid": row[7],
    }


async def get_ticket_by_uuid(
    uuid_str: str,
    guild_id: int,
):

    if not uuid_str:
        return None

    uuid_str = str(uuid_str).strip().strip("`").strip()

    if not uuid_str:
        return None

    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            """
            SELECT
                id,
                channel_id,
                guild_id,
                user_id,
                application,
                status,
                created_at,
                closed_at,
                claimed_by,
                close_reason,
                priority,
                claimed_at,
                closed_by,
                warned_inactive,
                uuid,
                control_message_id,
                label,
                form_response,
                waiting_on,
                waiting_changed_at
            FROM tickets
            WHERE
                guild_id=?
                AND (
                    uuid=?
                    OR substr(uuid, 1, length(?))=?
                    OR substr(uuid, -length(?))=?
                )
            ORDER BY CASE WHEN uuid=? THEN 0 ELSE 1 END, id DESC
            LIMIT 2
        """,
            (
                guild_id,
                uuid_str,
                uuid_str,
                uuid_str,
                uuid_str,
                uuid_str,
                uuid_str,
            ),
        )

        rows = await cursor.fetchall()

    row = next((item for item in rows if item[14] == uuid_str), None)
    if row is None and len(rows) == 1:
        row = rows[0]

    if not row:
        return None

    return {
        "id": row[0],
        "channel_id": row[1],
        "guild_id": row[2],
        "user_id": row[3],
        "application": row[4],
        "status": row[5],
        "created_at": row[6],
        "closed_at": row[7],
        "claimed_by": row[8],
        "close_reason": row[9],
        "priority": row[10],
        "claimed_at": row[11],
        "closed_by": row[12],
        "warned_inactive": row[13],
        "uuid": row[14],
        "control_message_id": row[15],
        "label": row[16],
        "form_response": json.loads(row[17]) if row[17] else [],
        "waiting_on": row[18] or "staff",
        "waiting_changed_at": row[19],
    }


async def remove_user_warning(user_id: int, guild_id: int, warn_id=None):

    if not guild_id:
        raise ValueError("guild_id is required")

    async with aiosqlite.connect(config.DATABASE) as db:
        if warn_id is not None:
            warn_str = str(warn_id).strip().strip("`").strip()

            numeric_id = int(warn_str) if warn_str.isdigit() else -1

            cursor = await db.execute(
                """
                    SELECT
                        id,
                        reason,
                        timestamp,
                        uuid,
                        user_id
                    FROM infractions
                    WHERE
                        (
                            uuid=?
                            OR substr(uuid, 1, length(?))=?
                            OR substr(uuid, -length(?))=?
                            OR id=?
                        )
                        AND guild_id=?
                        AND user_id=?
                        AND action_type='WARN'
                    ORDER BY CASE WHEN uuid=? OR id=? THEN 0 ELSE 1 END, id DESC
                    LIMIT 2
            """,
                (
                    warn_str,
                    warn_str,
                    warn_str,
                    warn_str,
                    warn_str,
                    numeric_id,
                    guild_id,
                    user_id,
                    warn_str,
                    numeric_id,
                ),
            )

            rows = await cursor.fetchall()
            row = next(
                (item for item in rows if item[3] == warn_str or item[0] == numeric_id),
                None,
            )
            if row is None and len(rows) == 1:
                row = rows[0]

            if not row:
                return 0, []

            infraction_id = row[0]

            await db.execute(
                """
                DELETE FROM infractions
                WHERE id=?
                """,
                (infraction_id,),
            )

            await db.commit()

            log_db(
                "DELETE",
                "infractions",
                (
                    f"Removed warning #{infraction_id} "
                    f"(UUID: {row[3]}) "
                    f"for User ID {row[4]}"
                ),
            )

            await remove_infraction_mirrors([row[3]])

            return 1, [
                {
                    "id": row[0],
                    "reason": row[1],
                    "timestamp": row[2],
                    "uuid": row[3],
                    "user_id": row[4],
                }
            ]

        cursor = await db.execute(
            """
                SELECT
                    id,
                    reason,
                    timestamp,
                    uuid,
                    user_id
                FROM infractions
                WHERE
                    user_id=?
                    AND guild_id=?
                    AND action_type='WARN'
        """,
            (user_id, guild_id),
        )

        rows = await cursor.fetchall()

        if not rows:
            return 0, []

        await db.execute(
            "DELETE FROM infractions WHERE user_id=? AND guild_id=? AND action_type='WARN'",
            (user_id, guild_id),
        )

        await db.commit()

        log_db(
            "DELETE",
            "infractions",
            (f"Cleared {len(rows)} warnings for User ID {user_id}"),
        )

        await remove_infraction_mirrors([row[3] for row in rows])

        return len(rows), [
            {
                "id": row[0],
                "reason": row[1],
                "timestamp": row[2],
                "uuid": row[3],
                "user_id": row[4],
            }
            for row in rows
        ]


async def remove_infraction_by_uuid(
    uuid_str: str,
    guild_id: int,
):

    if not uuid_str:
        return None

    uuid_str = str(uuid_str).strip().strip("`").strip()

    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            """
            SELECT
                id,
                user_id,
                action_type,
                reason,
                timestamp,
                uuid
            FROM infractions
            WHERE
                guild_id=?
                AND (
                    uuid=?
                    OR substr(uuid, 1, length(?))=?
                    OR substr(uuid, -length(?))=?
                )
            ORDER BY CASE WHEN uuid=? THEN 0 ELSE 1 END, id DESC
            LIMIT 2
        """,
            (
                guild_id,
                uuid_str,
                uuid_str,
                uuid_str,
                uuid_str,
                uuid_str,
                uuid_str,
            ),
        )

        rows = await cursor.fetchall()
        row = next((item for item in rows if item[5] == uuid_str), None)
        if row is None and len(rows) == 1:
            row = rows[0]

        if not row:
            return None

        await db.execute(
            """
            DELETE FROM infractions
            WHERE id=?
            """,
            (row[0],),
        )

        await db.commit()

    log_db(
        "DELETE",
        "infractions",
        (f"Removed infraction UUID: {row[5]} ({row[2]}) for User ID {row[1]}"),
    )

    await remove_infraction_mirrors([row[5]])

    return {
        "id": row[0],
        "user_id": row[1],
        "action_type": row[2],
        "reason": row[3],
        "timestamp": row[4],
        "uuid": row[5],
    }


async def remove_infraction_mirrors(infraction_uuids):
    monitor_directory = os.path.join(config.BASE_DIR, "MonitorUUID")
    for infraction_uuid in infraction_uuids:
        if not infraction_uuid:
            continue
        record_path = os.path.join(monitor_directory, f"{infraction_uuid}.txt")
        if not os.path.isfile(record_path):
            continue
        try:
            await asyncio.to_thread(os.remove, record_path)
        except OSError as error:
            log_exception(
                "DATABASE",
                error,
                context=f"Infraction mirror could not be removed for {infraction_uuid}",
            )


async def increment_user_activity(
    user_id: int, guild_id: int, has_bad_word: bool = False
):

    if not guild_id:
        raise ValueError("guild_id is required")

    tz = pytz.timezone(config.get_timezone(guild_id))

    now_str = datetime.now(tz).strftime("%d/%m/%Y - %H:%M")

    gid = guild_id

    async with aiosqlite.connect(config.DATABASE) as db:
        bad_inc = 1 if has_bad_word else 0

        await db.execute(
            """
            INSERT INTO user_stats (
                guild_id,
                user_id,
                message_count,
                bad_word_count,
                last_active
            )
            VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(guild_id, user_id)
            DO UPDATE SET
                message_count = message_count + 1,
                bad_word_count = bad_word_count + excluded.bad_word_count,
                last_active = excluded.last_active
        """,
            (gid, user_id, bad_inc, now_str),
        )

        await db.commit()

        if has_bad_word:
            log_db(
                "UPSERT",
                "user_stats",
                (f"Guild: {gid}, User: {user_id}, Bad Word: True"),
            )


async def flush_user_activity(entries):
    rows = []
    for (guild_id, user_id), counts in entries.items():
        tz = pytz.timezone(config.get_timezone(guild_id))
        rows.append(
            (
                int(guild_id),
                int(user_id),
                int(counts["messages"]),
                int(counts["bad_words"]),
                datetime.now(tz).strftime("%d/%m/%Y - %H:%M"),
            )
        )
    if not rows:
        return 0
    async with aiosqlite.connect(config.DATABASE) as db:
        await db.executemany(
            """
            INSERT INTO user_stats (
                guild_id,
                user_id,
                message_count,
                bad_word_count,
                last_active
            )
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id)
            DO UPDATE SET
                message_count = message_count + excluded.message_count,
                bad_word_count = bad_word_count + excluded.bad_word_count,
                last_active = excluded.last_active
        """,
            rows,
        )
        await db.commit()
    return len(rows)


async def get_user_stats(user_id: int, guild_id: int):

    if not guild_id:
        raise ValueError("guild_id is required")

    gid = guild_id

    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            """
            SELECT
                user_id,
                message_count,
                bad_word_count,
                last_active
            FROM user_stats
            WHERE user_id=? AND guild_id=?
        """,
            (user_id, gid),
        )

        row = await cursor.fetchone()

    if row:
        return {
            "user_id": row[0],
            "message_count": row[1],
            "bad_word_count": row[2],
            "last_active": row[3],
        }

    return {
        "user_id": user_id,
        "message_count": 0,
        "bad_word_count": 0,
        "last_active": "Never",
    }


async def set_afk_status(guild_id, user_id, reason, set_at):
    async with aiosqlite.connect(config.DATABASE) as db:
        await db.execute(
            "INSERT INTO afk_status(guild_id, user_id, reason, set_at) VALUES(?, ?, ?, ?) ON CONFLICT(guild_id, user_id) DO UPDATE SET reason=excluded.reason, set_at=excluded.set_at",
            (int(guild_id), int(user_id), reason, set_at),
        )
        await db.commit()


async def clear_afk_status(guild_id, user_id):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "DELETE FROM afk_status WHERE guild_id=? AND user_id=?",
            (int(guild_id), int(user_id)),
        )
        await db.commit()
    return cursor.rowcount == 1


async def get_afk_statuses(guild_id, user_ids):
    ids = sorted({int(user_id) for user_id in user_ids})
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            f"SELECT user_id, reason, set_at FROM afk_status WHERE guild_id=? AND user_id IN ({placeholders})",
            (int(guild_id), *ids),
        )
        rows = await cursor.fetchall()
    return [{"user_id": row[0], "reason": row[1], "set_at": row[2]} for row in rows]


async def get_all_afk_user_ids():
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute("SELECT guild_id, user_id FROM afk_status")
        rows = await cursor.fetchall()
    return {(row[0], row[1]) for row in rows}


async def process_afk_message(guild_id, author_id, mentioned_user_ids):
    ids = sorted(
        {
            int(user_id)
            for user_id in mentioned_user_ids
            if int(user_id) != int(author_id)
        }
    )
    async with aiosqlite.connect(config.DATABASE) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT user_id, reason, set_at FROM afk_status WHERE guild_id=? AND user_id=?",
            (int(guild_id), int(author_id)),
        )
        row = await cursor.fetchone()
        removed = (
            {"user_id": row[0], "reason": row[1], "set_at": row[2]}
            if row is not None
            else None
        )
        if removed:
            await db.execute(
                "DELETE FROM afk_status WHERE guild_id=? AND user_id=?",
                (int(guild_id), int(author_id)),
            )
        records = []
        if ids:
            placeholders = ",".join("?" for _ in ids)
            cursor = await db.execute(
                f"SELECT user_id, reason, set_at FROM afk_status WHERE guild_id=? AND user_id IN ({placeholders})",
                (int(guild_id), *ids),
            )
            records = [
                {"user_id": row[0], "reason": row[1], "set_at": row[2]}
                for row in await cursor.fetchall()
            ]
        await db.commit()
    return removed, records


async def set_approval_rule(
    guild_id,
    action_type,
    enabled,
    approver_role_id,
    required_approvals,
    request_channel_id,
    expiry_minutes,
    senior_bypass,
    updated_by,
    updated_at,
):
    action = str(action_type).strip().upper()
    async with aiosqlite.connect(config.DATABASE) as db:
        await db.execute(
            "INSERT INTO approval_rules(guild_id, action_type, enabled, approver_role_id, required_approvals, request_channel_id, expiry_minutes, senior_bypass, updated_by, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(guild_id, action_type) DO UPDATE SET enabled=excluded.enabled, approver_role_id=excluded.approver_role_id, required_approvals=excluded.required_approvals, request_channel_id=excluded.request_channel_id, expiry_minutes=excluded.expiry_minutes, senior_bypass=excluded.senior_bypass, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
            (
                int(guild_id),
                action,
                int(bool(enabled)),
                int(approver_role_id or 0),
                int(required_approvals),
                int(request_channel_id or 0),
                int(expiry_minutes),
                int(bool(senior_bypass)),
                int(updated_by),
                updated_at,
            ),
        )
        await db.commit()


async def get_approval_rule(guild_id, action_type):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "SELECT action_type, enabled, approver_role_id, required_approvals, request_channel_id, expiry_minutes, senior_bypass, updated_by, updated_at FROM approval_rules WHERE guild_id=? AND action_type=?",
            (int(guild_id), str(action_type).strip().upper()),
        )
        row = await cursor.fetchone()
    if row is None:
        return None
    keys = (
        "action_type",
        "enabled",
        "approver_role_id",
        "required_approvals",
        "request_channel_id",
        "expiry_minutes",
        "senior_bypass",
        "updated_by",
        "updated_at",
    )
    result = dict(zip(keys, row, strict=True))
    result["enabled"] = bool(result["enabled"])
    result["senior_bypass"] = bool(result["senior_bypass"])
    return result


async def get_approval_rules(guild_id):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "SELECT action_type FROM approval_rules WHERE guild_id=? ORDER BY action_type",
            (int(guild_id),),
        )
        actions = [row[0] for row in await cursor.fetchall()]
    return [await get_approval_rule(guild_id, action) for action in actions]


async def create_approval_request(
    guild_id,
    action_type,
    requester_id,
    target_id,
    target_name,
    reason,
    payload,
    required_approvals,
    request_channel_id,
    expiry_minutes,
    created_at,
):
    request_uuid = f"APR-{uuid_lib.uuid4()}"
    expires_at = (
        datetime.fromisoformat(created_at) + timedelta(minutes=int(expiry_minutes))
    ).isoformat()
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "INSERT INTO approval_requests(request_uuid, guild_id, action_type, requester_id, target_id, target_name, reason, payload, status, required_approvals, request_channel_id, created_at, expires_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)",
            (
                request_uuid,
                int(guild_id),
                str(action_type).strip().upper(),
                int(requester_id),
                int(target_id),
                str(target_name)[:100],
                str(reason)[:500],
                json.dumps(payload, ensure_ascii=False),
                int(required_approvals),
                int(request_channel_id),
                created_at,
                expires_at,
            ),
        )
        await db.commit()
    return {
        "id": cursor.lastrowid,
        "request_uuid": request_uuid,
        "expires_at": expires_at,
    }


async def set_approval_message(request_uuid, guild_id, message_id):
    async with aiosqlite.connect(config.DATABASE) as db:
        await db.execute(
            "UPDATE approval_requests SET request_message_id=? WHERE request_uuid=? AND guild_id=?",
            (int(message_id), request_uuid, int(guild_id)),
        )
        await db.commit()


async def get_approval_request(request_uuid, guild_id):
    columns = (
        "id",
        "request_uuid",
        "guild_id",
        "action_type",
        "requester_id",
        "target_id",
        "target_name",
        "reason",
        "payload",
        "status",
        "required_approvals",
        "request_channel_id",
        "request_message_id",
        "created_at",
        "expires_at",
        "decided_at",
        "result_uuid",
        "result_message",
    )
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            f"SELECT {', '.join(columns)} FROM approval_requests WHERE request_uuid=? AND guild_id=?",
            (str(request_uuid).strip(), int(guild_id)),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        vote_cursor = await db.execute(
            "SELECT approver_id, decision, reason, created_at FROM approval_votes WHERE request_id=? ORDER BY created_at",
            (row[0],),
        )
        votes = await vote_cursor.fetchall()
    result = dict(zip(columns, row, strict=True))
    result["payload"] = json.loads(result["payload"])
    result["votes"] = [
        {
            "approver_id": vote[0],
            "decision": vote[1],
            "reason": vote[2],
            "created_at": vote[3],
        }
        for vote in votes
    ]
    return result


async def get_approval_requests(guild_id, statuses=None, limit=20):
    selected = [str(status).strip().upper() for status in (statuses or [])]
    parameters = [int(guild_id)]
    condition = "guild_id=?"
    if selected:
        placeholders = ",".join("?" for _ in selected)
        condition += f" AND status IN ({placeholders})"
        parameters.extend(selected)
    parameters.append(max(1, min(int(limit), 50)))
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            f"SELECT request_uuid, action_type, requester_id, target_id, target_name, status, required_approvals, created_at, expires_at FROM approval_requests WHERE {condition} ORDER BY created_at ASC LIMIT ?",
            tuple(parameters),
        )
        rows = await cursor.fetchall()
    return [
        {
            "request_uuid": row[0],
            "action_type": row[1],
            "requester_id": row[2],
            "target_id": row[3],
            "target_name": row[4],
            "status": row[5],
            "required_approvals": row[6],
            "created_at": row[7],
            "expires_at": row[8],
        }
        for row in rows
    ]


async def expire_approval_requests(expired_at, guild_id=None):
    parameters = [expired_at, expired_at]
    condition = "status IN ('PENDING', 'NEEDS_DETAILS') AND expires_at<=?"
    if guild_id is not None:
        condition += " AND guild_id=?"
        parameters.append(int(guild_id))
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            f"UPDATE approval_requests SET status='EXPIRED', decided_at=? WHERE {condition}",
            tuple(parameters),
        )
        await db.commit()
    return cursor.rowcount


async def vote_approval_request(
    request_uuid,
    guild_id,
    approver_id,
    decision,
    reason,
    decided_at,
):
    normalized_decision = str(decision).strip().upper()
    async with aiosqlite.connect(config.DATABASE) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT id, requester_id, status, required_approvals, expires_at FROM approval_requests WHERE request_uuid=? AND guild_id=?",
            (str(request_uuid).strip(), int(guild_id)),
        )
        row = await cursor.fetchone()
        if row is None:
            await db.rollback()
            return {"status": "NOT_FOUND"}
        request_id, requester_id, status, required_approvals, expires_at = row
        if status not in {"PENDING", "NEEDS_DETAILS"}:
            await db.rollback()
            return {"status": status}
        if datetime.fromisoformat(expires_at) <= datetime.fromisoformat(decided_at):
            await db.execute(
                "UPDATE approval_requests SET status='EXPIRED', decided_at=? WHERE id=?",
                (decided_at, request_id),
            )
            await db.commit()
            return {"status": "EXPIRED"}
        if int(approver_id) == int(requester_id):
            await db.rollback()
            return {"status": "SELF_APPROVAL"}
        if normalized_decision == "DENY":
            await db.execute(
                "INSERT OR REPLACE INTO approval_votes(request_id, approver_id, decision, reason, created_at) VALUES(?, ?, 'DENY', ?, ?)",
                (request_id, int(approver_id), str(reason or "")[:500], decided_at),
            )
            await db.execute(
                "UPDATE approval_requests SET status='DENIED', decided_at=?, result_message=? WHERE id=?",
                (decided_at, str(reason or "Denied")[:500], request_id),
            )
            await db.commit()
            return {"status": "DENIED"}
        if normalized_decision == "DETAILS":
            await db.execute(
                "INSERT OR REPLACE INTO approval_votes(request_id, approver_id, decision, reason, created_at) VALUES(?, ?, 'DETAILS', ?, ?)",
                (request_id, int(approver_id), str(reason or "")[:500], decided_at),
            )
            await db.execute(
                "UPDATE approval_requests SET status='NEEDS_DETAILS', result_message=? WHERE id=?",
                (str(reason or "More information requested")[:500], request_id),
            )
            await db.commit()
            return {"status": "NEEDS_DETAILS"}
        await db.execute(
            "INSERT OR REPLACE INTO approval_votes(request_id, approver_id, decision, reason, created_at) VALUES(?, ?, 'APPROVE', ?, ?)",
            (request_id, int(approver_id), str(reason or "")[:500], decided_at),
        )
        count_cursor = await db.execute(
            "SELECT COUNT(*) FROM approval_votes WHERE request_id=? AND decision='APPROVE'",
            (request_id,),
        )
        approval_count = (await count_cursor.fetchone())[0]
        ready = approval_count >= required_approvals
        if ready:
            await db.execute(
                "UPDATE approval_requests SET status='APPROVED', decided_at=? WHERE id=?",
                (decided_at, request_id),
            )
        elif status == "NEEDS_DETAILS":
            await db.execute(
                "UPDATE approval_requests SET status='PENDING' WHERE id=?",
                (request_id,),
            )
        await db.commit()
    return {
        "status": "APPROVED" if ready else "PENDING",
        "approval_count": approval_count,
        "required_approvals": required_approvals,
    }


async def complete_approval_request(
    request_uuid, guild_id, status, result_uuid=None, result_message=None
):
    normalized_status = str(status).strip().upper()
    if normalized_status not in {"EXECUTED", "FAILED"}:
        raise ValueError("Invalid completion status")
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE approval_requests SET status=?, result_uuid=?, result_message=? WHERE request_uuid=? AND guild_id=? AND status IN ('APPROVED', 'EXECUTING')",
            (
                normalized_status,
                result_uuid,
                str(result_message or "")[:500],
                str(request_uuid).strip(),
                int(guild_id),
            ),
        )
        await db.commit()
    return cursor.rowcount == 1


async def claim_approval_execution(request_uuid, guild_id):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE approval_requests SET status='EXECUTING' WHERE request_uuid=? AND guild_id=? AND status='APPROVED'",
            (str(request_uuid).strip(), int(guild_id)),
        )
        await db.commit()
    return cursor.rowcount == 1


async def fail_stale_approval_executions(cutoff, updated_at):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE approval_requests SET status='FAILED', result_message=?, decided_at=? WHERE status IN ('APPROVED', 'EXECUTING') AND decided_at IS NOT NULL AND decided_at<=?",
            (
                "The approved action was interrupted before completion. Staff must verify the moderation state before submitting a replacement request.",
                updated_at,
                cutoff,
            ),
        )
        await db.commit()
    return cursor.rowcount


async def fail_pending_approval_request(request_uuid, guild_id, message):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE approval_requests SET status='FAILED', result_message=? WHERE request_uuid=? AND guild_id=? AND status='PENDING'",
            (str(message)[:500], str(request_uuid).strip(), int(guild_id)),
        )
        await db.commit()
    return cursor.rowcount == 1


async def cancel_pending_approval_requests(guild_id, action_type, message, updated_at):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE approval_requests SET status='FAILED', result_message=?, decided_at=? WHERE guild_id=? AND action_type=? AND status IN ('PENDING', 'NEEDS_DETAILS', 'APPROVED')",
            (
                str(message)[:500],
                updated_at,
                int(guild_id),
                str(action_type).strip().upper(),
            ),
        )
        await db.commit()
    return cursor.rowcount


async def add_approval_details(
    request_uuid, guild_id, requester_id, details, updated_at
):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE approval_requests SET reason=reason || '\n\nAdditional details:\n' || ?, status='PENDING', result_message=NULL WHERE request_uuid=? AND guild_id=? AND requester_id=? AND status='NEEDS_DETAILS' AND expires_at>?",
            (
                str(details)[:1000],
                str(request_uuid).strip(),
                int(guild_id),
                int(requester_id),
                updated_at,
            ),
        )
        await db.commit()
    return cursor.rowcount == 1


async def create_moderation_appeal(
    guild_id, appellant_id, infraction_uuid, action_type, reason, created_at
):
    appeal_uuid = f"APL-{uuid_lib.uuid4()}"
    try:
        async with aiosqlite.connect(config.DATABASE) as db:
            cursor = await db.execute(
                "INSERT INTO moderation_appeals(appeal_uuid, guild_id, appellant_id, infraction_uuid, action_type, reason, status, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)",
                (
                    appeal_uuid,
                    int(guild_id),
                    int(appellant_id),
                    str(infraction_uuid).strip(),
                    str(action_type).strip().upper(),
                    str(reason)[:1000],
                    created_at,
                    created_at,
                ),
            )
            await db.commit()
    except aiosqlite.IntegrityError:
        return None
    return {"id": cursor.lastrowid, "appeal_uuid": appeal_uuid}


async def get_moderation_appeal(appeal_uuid, guild_id):
    columns = (
        "id",
        "appeal_uuid",
        "guild_id",
        "appellant_id",
        "infraction_uuid",
        "action_type",
        "reason",
        "status",
        "staff_response",
        "reviewer_id",
        "created_at",
        "updated_at",
    )
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            f"SELECT {', '.join(columns)} FROM moderation_appeals WHERE appeal_uuid=? AND guild_id=?",
            (str(appeal_uuid).strip(), int(guild_id)),
        )
        row = await cursor.fetchone()
    return dict(zip(columns, row, strict=True)) if row else None


async def get_moderation_appeals(guild_id, statuses=None, limit=20):
    selected = [str(status).strip().upper() for status in (statuses or [])]
    parameters = [int(guild_id)]
    condition = "guild_id=?"
    if selected:
        placeholders = ",".join("?" for _ in selected)
        condition += f" AND status IN ({placeholders})"
        parameters.extend(selected)
    parameters.append(max(1, min(int(limit), 50)))
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            f"SELECT appeal_uuid, appellant_id, infraction_uuid, action_type, status, created_at FROM moderation_appeals WHERE {condition} ORDER BY created_at ASC LIMIT ?",
            tuple(parameters),
        )
        rows = await cursor.fetchall()
    return [
        {
            "appeal_uuid": row[0],
            "appellant_id": row[1],
            "infraction_uuid": row[2],
            "action_type": row[3],
            "status": row[4],
            "created_at": row[5],
        }
        for row in rows
    ]


async def update_moderation_appeal(
    appeal_uuid, guild_id, status, staff_response, reviewer_id, updated_at
):
    allowed = {"PENDING", "NEEDS_DETAILS", "ACCEPTED", "DENIED", "FAILED"}
    normalized_status = str(status).strip().upper()
    if normalized_status not in allowed:
        raise ValueError("Invalid appeal status")
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE moderation_appeals SET status=?, staff_response=?, reviewer_id=?, updated_at=? WHERE appeal_uuid=? AND guild_id=? AND status IN ('PENDING', 'NEEDS_DETAILS')",
            (
                normalized_status,
                str(staff_response or "")[:1000],
                int(reviewer_id) if reviewer_id else None,
                updated_at,
                str(appeal_uuid).strip(),
                int(guild_id),
            ),
        )
        await db.commit()
    return cursor.rowcount == 1


async def claim_moderation_appeal(appeal_uuid, guild_id, reviewer_id, updated_at):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE moderation_appeals SET status='REVIEWING', reviewer_id=?, updated_at=? WHERE appeal_uuid=? AND guild_id=? AND status IN ('PENDING', 'NEEDS_DETAILS')",
            (
                int(reviewer_id),
                updated_at,
                str(appeal_uuid).strip(),
                int(guild_id),
            ),
        )
        await db.commit()
    return cursor.rowcount == 1


async def complete_moderation_appeal(
    appeal_uuid, guild_id, status, staff_response, reviewer_id, updated_at
):
    normalized_status = str(status).strip().upper()
    if normalized_status not in {"NEEDS_DETAILS", "ACCEPTED", "DENIED", "FAILED"}:
        raise ValueError("Invalid appeal completion status")
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE moderation_appeals SET status=?, staff_response=?, reviewer_id=?, updated_at=? WHERE appeal_uuid=? AND guild_id=? AND status='REVIEWING' AND reviewer_id=?",
            (
                normalized_status,
                str(staff_response or "")[:1000],
                int(reviewer_id),
                updated_at,
                str(appeal_uuid).strip(),
                int(guild_id),
                int(reviewer_id),
            ),
        )
        await db.commit()
    return cursor.rowcount == 1


async def fail_stale_appeal_reviews(cutoff, updated_at):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE moderation_appeals SET status='FAILED', staff_response=?, updated_at=? WHERE status='REVIEWING' AND updated_at<=?",
            (
                "The review was interrupted before completion. Staff must verify the moderation state before a new appeal is created.",
                updated_at,
                cutoff,
            ),
        )
        await db.commit()
    return cursor.rowcount


async def add_appeal_details(appeal_uuid, guild_id, appellant_id, details, updated_at):
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            "UPDATE moderation_appeals SET reason=reason || '\n\nAdditional details:\n' || ?, status='PENDING', updated_at=? WHERE appeal_uuid=? AND guild_id=? AND appellant_id=? AND status='NEEDS_DETAILS'",
            (
                str(details)[:1000],
                updated_at,
                str(appeal_uuid).strip(),
                int(guild_id),
                int(appellant_id),
            ),
        )
        await db.commit()
    return cursor.rowcount == 1


async def get_risk_records(guild_id, user_id=None):
    parameters = [int(guild_id)]
    condition = "i.guild_id=? AND NOT EXISTS (SELECT 1 FROM moderation_appeals a WHERE a.guild_id=i.guild_id AND a.infraction_uuid=i.uuid AND a.status='ACCEPTED')"
    if user_id is not None:
        condition += " AND i.user_id=?"
        parameters.append(int(user_id))
    async with aiosqlite.connect(config.DATABASE) as db:
        cursor = await db.execute(
            f"SELECT i.user_id, i.action_type, i.timestamp, i.uuid FROM infractions i WHERE {condition} ORDER BY i.id DESC",
            tuple(parameters),
        )
        rows = await cursor.fetchall()
    return [
        {
            "user_id": row[0],
            "action_type": row[1],
            "timestamp": row[2],
            "uuid": row[3],
        }
        for row in rows
    ]
