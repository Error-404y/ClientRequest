from datetime import datetime

import discord
import pytz
from discord import app_commands
from discord.ext import commands

import config
from utils.database import (
    add_setup_admin,
    purge_guild_data,
    remove_setup_admin,
    reset_guild_settings,
    save_guild_settings,
)
from utils.embeds import build, estimate_response_time, icon_url, ticket_panel
from utils.embeds import error as error_embed
from utils.embeds import success as success_embed
from utils.logger import log_exception, log_interaction
from utils.permissions import can_manage_setup_admins, can_setup, is_staff
from utils.ticket_database import (
    get_staff_availability,
    get_ticket_panels,
    register_ticket_panel,
    remove_ticket_panel,
)
from views.base import ReliableView
from views.dropdown import TicketPanel


def parse_ticket_options(value):
    if not value:
        return list(config.DEFAULT_TICKET_OPTIONS)
    options = []
    for item in value.split(","):
        cleaned = " ".join(item.strip().split())
        if 2 <= len(cleaned) <= 50 and cleaned.casefold() not in {
            entry.casefold() for entry in options
        }:
            options.append(cleaned)
    return options[:10] or list(config.DEFAULT_TICKET_OPTIONS)


def setup_permission_report(guild, needs_role_creation=False):
    member = guild.me
    if member is None:
        return ["Bot member could not be resolved"]
    permissions = member.guild_permissions
    required = {
        "Manage Channels": permissions.manage_channels,
        "View Channels": permissions.view_channel,
        "Send Messages": permissions.send_messages,
        "Embed Links": permissions.embed_links,
        "Attach Files": permissions.attach_files,
        "Read Message History": permissions.read_message_history,
        "Moderate Members": getattr(permissions, "moderate_members", False),
        "Manage Server": getattr(permissions, "manage_guild", False),
    }
    if needs_role_creation:
        required["Manage Roles"] = permissions.manage_roles
    return [name for name, available in required.items() if not available]


def public_install_permissions():
    return discord.Permissions(
        view_channel=True,
        send_messages=True,
        embed_links=True,
        attach_files=True,
        read_message_history=True,
        manage_channels=True,
        manage_roles=True,
        kick_members=True,
        ban_members=True,
        moderate_members=True,
        manage_guild=True,
    )


def resource_report(guild, settings):
    if not settings or not settings.get("SETUP_COMPLETE"):
        return ["Setup is not complete"]
    resources = {
        "Ticket category": (
            settings.get("TICKET_CATEGORY_ID"),
            discord.CategoryChannel,
        ),
        "Archive category": (
            settings.get("TICKET_ARCHIVE_CATEGORY_ID"),
            discord.CategoryChannel,
        ),
        "Ticket panel channel": (
            settings.get("TICKET_PANEL_CHANNEL_ID"),
            discord.TextChannel,
        ),
        "Logging channel": (settings.get("LOG_CHANNEL_ID"), discord.TextChannel),
    }
    issues = []
    for name, (resource_id, expected_type) in resources.items():
        resource = guild.get_channel(resource_id) if resource_id else None
        if not isinstance(resource, expected_type):
            issues.append(f"{name} is missing")
    panel_channel = guild.get_channel(settings.get("TICKET_PANEL_CHANNEL_ID", 0))
    if isinstance(panel_channel, discord.TextChannel):
        panel_category = panel_channel.category
        if (
            panel_channel.name != "ticket"
            or panel_category is None
            or panel_category.name != "ticket-system"
        ):
            issues.append(
                "Ticket panel must be #ticket inside the ticket-system category"
            )
    staff_role_id = settings.get("MOD_ROLE", 0)
    if not staff_role_id or guild.get_role(staff_role_id) is None:
        issues.append("Staff role is missing")
    return issues


def resource_links():
    return " | ".join(
        f"[{label}]({url})"
        for label, url in (
            ("Support Server", config.SUPPORT_SERVER_URL),
            ("Privacy Policy", config.PRIVACY_POLICY_URL),
            ("Terms of Service", config.TERMS_OF_SERVICE_URL),
        )
        if url
    )


def welcome_embed(guild):
    return build(
        f"Welcome to {config.BOT_NAME}",
        f"Private support tickets, staff tools and moderation for **{guild.name}**.",
        fields=(
            (
                "Get Started",
                "1. Run `/setup start` and choose your staff role.\n"
                "2. Check the new `#ticket` panel and set your ticket types.\n"
                "3. Run `/doctorz scan` to confirm the setup.",
                False,
            ),
            (
                "What You Get",
                "Members open tickets from `#ticket`. Staff claim, label, transfer and "
                "close them with transcripts. Moderation actions get case IDs, optional "
                "senior approval and private appeals.",
                False,
            ),
            (
                "Who Can Configure",
                "The server owner, administrators and members added with `/add admin`.",
                False,
            ),
            ("Links", resource_links(), False),
        ),
        footer="Run /help for every command",
        thumbnail=icon_url(guild),
    )


HELP_CATEGORIES = (
    ("overview", "Start Here", "The most important workflows"),
    ("members", "Members", "Tickets, AFK status and appeals"),
    ("tickets", "Ticket Team", "Claim, organize and close tickets"),
    ("moderation", "Moderation", "Warn, time out, kick and ban"),
    ("governance", "Approvals and Appeals", "Senior review, risk levels and appeals"),
    ("automod", "AutoMod", "Native Discord protection"),
    ("setup", "Setup", "Configure, repair and inspect the bot"),
)
HELP_WORKFLOWS = {
    "overview": (
        (
            "Get Support",
            "Open the `#ticket` panel, pick a type and answer the form. "
            "A private channel opens for you and the staff team.",
        ),
        (
            "Handle Tickets",
            "Your first reply claims the ticket. Use the buttons to close it and "
            "`/waitingz`, `/transferz` and `/labelz` to organize it.",
        ),
        (
            "Moderate",
            "Use `/warnz`, `/mutez`, `/kickz`, `/banz` or `/unbanz`. Every action gets "
            "a case ID and can require senior approval.",
        ),
        ("Configure", "Run `/setup start` once. Pick a category below for all commands."),
    ),
    "members": (
        (
            "Open a Ticket",
            "Use the dropdown in `#ticket`. One open ticket per type; a ticket closed "
            "recently is reopened instead.",
        ),
        (
            "AFK Status",
            "Run `/setafkz` with a reason. Mentions get an away notice until your next message.",
        ),
        (
            "Appeal an Action",
            "Run `/appealz submit` with the case ID from your notice. "
            "Check the result with `/appealz view`.",
        ),
    ),
    "tickets": (
        (
            "Claim and Organize",
            "The first staff reply claims a ticket. Claim or unclaim with the buttons, "
            "hand over with `/transferz`, classify with `/labelz`.",
        ),
        (
            "Response State",
            "Member replies set Waiting for Staff, staff replies set Waiting for User. "
            "Correct it with `/waitingz`. Inactivity closing only applies while waiting "
            "for the user.",
        ),
        (
            "Workload",
            "Set `/availability`, enable `/setup autoassign`, compare with `/stats` "
            "and `/leaderboard`.",
        ),
        (
            "Close",
            "Close with a reason from the ticket buttons. The transcript is archived "
            "and the member is notified.",
        ),
    ),
    "moderation": (
        (
            "Apply an Action",
            "Pick the member and give a reason. `/mutez` also takes a duration. "
            "Bans, kicks and unbans ask for confirmation.",
        ),
        (
            "Track Cases",
            "`/historyz` shows a member's record. `/infraction` looks up one case or "
            "ticket ID and can remove a case.",
        ),
        (
            "Remove Warnings",
            "`/warnremovez` removes one or all warnings. Senior approval is awaited "
            "when enabled.",
        ),
    ),
    "governance": (
        (
            "Senior Approval",
            "The owner sets rules with `/approvalz configure`. Reviewers approve, deny "
            "or request details on the queued message. `/approvalz pending` lists "
            "open requests.",
        ),
        (
            "Risk Review",
            "`/riskz user` and `/riskz server` rate members from 1 to 5 as a review "
            "aid. Nothing is punished automatically.",
        ),
        (
            "Appeals",
            "Staff work through `/appealz pending` and decide with `/appealz review`. "
            "Accepted actions are reversed when possible.",
        ),
    ),
    "automod": (
        (
            "Set Up",
            "`/automodz setup` creates the managed rules and picks the alert channel. "
            "Compatible existing rules are reused.",
        ),
        (
            "Control",
            "`/automodz status`, `/automodz enable` and `/automodz disable` manage "
            "all rules at once.",
        ),
        (
            "Keywords and Exemptions",
            "`/automodz addword` and `/automodz removeword` manage the keyword list. "
            "`/automodz exemptrole` and `/automodz exemptchannel` add exceptions.",
        ),
    ),
    "setup": (
        (
            "First Setup",
            "`/setup start` creates the ticket category, panel, archive and log "
            "channel and publishes the panel.",
        ),
        (
            "Changes",
            "`/setup staff`, `/setup tickets` and `/setup autoassign`. Only the owner "
            "can `/add admin` or `/remove admin`.",
        ),
        (
            "Check and Repair",
            "`/setup status` for a quick view, `/doctorz scan` or `/doctorz repair` "
            "for a deeper check.",
        ),
        (
            "Bot Health",
            "`/healthz` for the summary, `/debugz` for a full diagnostic, "
            "`/debugerror` for one error reference.",
        ),
    ),
}
MEMBER_COMMANDS = {
    "help",
    "invite",
    "privacy",
    "setafkz",
    "appealz submit",
    "appealz view",
    "appealz details",
}
COMMAND_CATEGORIES = {
    "availability": "tickets",
    "availabilitylist": "tickets",
    "leaderboard": "tickets",
    "labelz": "tickets",
    "stats": "tickets",
    "transferz": "tickets",
    "waitingz": "tickets",
    "ticketformz": "tickets",
    "updatez": "tickets",
    "banz": "moderation",
    "unbanz": "moderation",
    "kickz": "moderation",
    "warnz": "moderation",
    "warnremovez": "moderation",
    "historyz": "moderation",
    "infraction": "moderation",
    "mutez": "moderation",
    "approvalz": "governance",
    "appealz": "governance",
    "riskz": "governance",
    "automodz": "automod",
}
HIDDEN_COMMANDS = {"bbmaja", "bbmajaubb"}


def help_category_for(command_name):
    qualified = str(command_name).strip().casefold()
    if qualified in MEMBER_COMMANDS:
        return "members"
    return COMMAND_CATEGORIES.get(qualified.split(" ", 1)[0], "setup")


def help_commands(bot, category=None):
    found = [
        command
        for command in bot.tree.walk_commands()
        if not isinstance(command, app_commands.Group)
        and command.qualified_name not in HIDDEN_COMMANDS
        and (category is None or help_category_for(command.qualified_name) == category)
    ]
    return sorted(found, key=lambda command: command.qualified_name.casefold())


def help_command_sections(bot, category, maximum=950):
    sections = []
    current = []
    length = 0
    for command in help_commands(bot, category):
        line = f"`/{command.qualified_name}` {command.description}"
        if current and length + len(line) + 1 > maximum:
            sections.append("\n".join(current))
            current = []
            length = 0
        current.append(line)
        length += len(line) + 1
    if current:
        sections.append("\n".join(current))
    return sections


def help_center_embed(bot, category, guild=None):
    details = {key: (title, description) for key, title, description in HELP_CATEGORIES}
    category = category if category in HELP_WORKFLOWS else "overview"
    title, description = details[category]
    fields = [(name, value, False) for name, value in HELP_WORKFLOWS[category]]
    if category != "overview":
        sections = help_command_sections(bot, category) or ["No commands in this category."]
        for index, section in enumerate(sections, 1):
            fields.append(("Commands" if index == 1 else f"Commands {index}", section, False))
    if config.SUPPORT_SERVER_URL:
        fields.append(("Support", f"[Support server]({config.SUPPORT_SERVER_URL})", False))
    return build(
        f"Help | {title}",
        description,
        fields=fields,
        footer=f"{len(help_commands(bot))} slash commands | Pick a category below",
        thumbnail=icon_url(guild),
    )


class HelpCategorySelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(
                label=title,
                value=key,
                description=description[:100],
            )
            for key, title, description in HELP_CATEGORIES
        ]
        super().__init__(
            placeholder="Choose a help category",
            options=options,
            custom_id="maja_help_category",
        )

    async def callback(self, interaction):
        await interaction.response.edit_message(
            embed=help_center_embed(
                interaction.client, self.values[0], interaction.guild
            ),
            view=self.view,
        )


class HelpCenterView(ReliableView):
    def __init__(self, requester_id):
        super().__init__(timeout=600)
        self.requester_id = int(requester_id)
        self.add_item(HelpCategorySelect())

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        if interaction.user.id == self.requester_id:
            return True
        await interaction.response.send_message(
            embed=error_embed("Run `/help` to open your own Help Center."),
            ephemeral=True,
        )
        return False


class ResetSetupView(ReliableView):
    def __init__(self, requester_id, guild_id):
        super().__init__(timeout=60)
        self.requester_id = requester_id
        self.guild_id = guild_id

    @discord.ui.button(label="Confirm Reset", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Only the requester can confirm this reset."
                ),
                ephemeral=True,
            )
            return
        await reset_guild_settings(self.guild_id)
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content=None,
            embed=success_embed(
                "Configuration reset. Channels were kept. Run `/setup start` to configure again."
            ),
            view=self,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Only the requester can cancel this reset."
                ),
                ephemeral=True,
            )
            return
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content=None, embed=success_embed("Setup reset cancelled."), view=self
        )

    async def on_error(self, interaction, error, item):
        reference = log_exception(
            "ONBOARDING",
            error,
            guild=interaction.guild,
            channel=interaction.channel,
            user=interaction.user,
            context="Setup reset interaction failed",
        )
        message = (
            f"The reset action could not be completed. Error reference: `{reference}`"
        )
        if interaction.response.is_done():
            await interaction.followup.send(embed=error_embed(message), ephemeral=True)
        else:
            await interaction.response.send_message(
                embed=error_embed(message), ephemeral=True
            )


class Onboarding(commands.Cog):
    setup_group = app_commands.Group(
        name="setup", description="Configure the ticket system for this server"
    )
    add_group = app_commands.Group(
        name="add", description="Add access to the ticket system"
    )
    remove_group = app_commands.Group(
        name="remove", description="Remove access from the ticket system"
    )

    def __init__(self, bot):
        self.bot = bot
        self.ready_processed = False

    async def welcome_channel(self, guild):
        member = guild.me
        candidates = []
        if guild.system_channel:
            candidates.append(guild.system_channel)
        candidates.extend(
            channel for channel in guild.text_channels if channel not in candidates
        )
        for channel in candidates:
            permissions = channel.permissions_for(member) if member else None
            if (
                permissions
                and permissions.view_channel
                and permissions.send_messages
                and permissions.embed_links
            ):
                return channel
        return None

    async def deliver_welcome(self, guild):
        settings = config.GUILDS.get(guild.id) or config.normalize_guild_config(
            guild.id,
            {"NAME": guild.name, "SETUP_COMPLETE": False, "WELCOME_SENT": False},
        )
        if settings.get("WELCOME_SENT"):
            return False
        delivered = False
        channel = await self.welcome_channel(guild)
        try:
            if channel:
                await channel.send(embed=welcome_embed(guild))
                delivered = True
            elif guild.owner:
                await guild.owner.send(embed=welcome_embed(guild))
                delivered = True
        except discord.HTTPException as error:
            log_exception(
                "ONBOARDING",
                error,
                guild=guild,
                context="Welcome message delivery failed",
            )
        settings["NAME"] = guild.name
        settings["WELCOME_SENT"] = delivered
        await save_guild_settings(guild.id, settings)
        return delivered

    @commands.Cog.listener()
    async def on_guild_join(self, guild):
        await self.deliver_welcome(guild)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        await purge_guild_data(guild.id)

    @commands.Cog.listener()
    async def on_ready(self):
        if self.ready_processed:
            return
        self.ready_processed = True
        for guild in self.bot.guilds:
            if guild.id not in config.GUILDS or not config.GUILDS[guild.id].get(
                "WELCOME_SENT"
            ):
                await self.deliver_welcome(guild)

    async def require_setup_admin(self, interaction):
        if interaction.guild is None or not isinstance(
            interaction.user, discord.Member
        ):
            await interaction.response.send_message(
                embed=error_embed("This command can only be used inside a server."),
                ephemeral=True,
            )
            return False
        if not can_setup(interaction.user):
            await interaction.response.send_message(
                embed=error_embed(
                    "Setup commands are limited to the server owner, administrators and delegated setup admins."
                ),
                ephemeral=True,
            )
            return False
        return True

    async def require_admin_manager(self, interaction):
        if interaction.guild is None or not isinstance(
            interaction.user, discord.Member
        ):
            await interaction.response.send_message(
                embed=error_embed("This command can only be used inside a server."),
                ephemeral=True,
            )
            return False
        if not can_manage_setup_admins(interaction.user):
            await interaction.response.send_message(
                embed=error_embed(
                    "Only the server owner can manage setup administrators."
                ),
                ephemeral=True,
            )
            return False
        return True

    async def resolve_admin_member(self, guild, member, user_id):
        if member:
            return member
        if not user_id:
            return None
        cleaned = user_id.strip().removeprefix("<@").removesuffix(">").lstrip("!")
        if not cleaned.isdigit():
            return None
        member_id = int(cleaned)
        resolved = guild.get_member(member_id)
        if resolved:
            return resolved
        try:
            return await guild.fetch_member(member_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    async def resolve_staff_role(self, guild, requested_role, current_settings):
        if requested_role and requested_role != guild.default_role:
            return requested_role
        current_role_id = current_settings.get("MOD_ROLE", 0)
        current_role = guild.get_role(current_role_id) if current_role_id else None
        if current_role:
            return current_role
        existing = discord.utils.find(
            lambda role: role.name.casefold() == f"{config.BOT_NAME} staff".casefold(),
            guild.roles,
        )
        if existing:
            return existing
        return await guild.create_role(
            name=f"{config.BOT_NAME} Staff",
            color=discord.Color.from_rgb(88, 101, 242),
            mentionable=True,
            reason=f"{config.BOT_NAME} automatic setup",
        )

    async def ensure_category(self, guild, channel_id, name, overwrites):
        channel = guild.get_channel(channel_id) if channel_id else None
        if isinstance(channel, discord.CategoryChannel):
            return channel
        existing = discord.utils.find(
            lambda item: item.name.casefold() == name.casefold(), guild.categories
        )
        if existing:
            return existing
        return await guild.create_category(
            name=name,
            overwrites=overwrites,
            reason=f"{config.BOT_NAME} automatic setup",
        )

    async def ensure_text_channel(
        self, guild, channel_id, name, category, overwrites, topic
    ):
        channel = guild.get_channel(channel_id) if channel_id else None
        if isinstance(channel, discord.TextChannel):
            return channel
        existing = discord.utils.find(
            lambda item: (
                item.name.casefold() == name.casefold()
                and item.category_id == category.id
            ),
            guild.text_channels,
        )
        if existing:
            return existing
        return await guild.create_text_channel(
            name=name,
            category=category,
            overwrites=overwrites,
            topic=topic,
            reason=f"{config.BOT_NAME} automatic setup",
        )

    def is_ticket_panel_message(self, message):
        return any(
            getattr(component, "custom_id", None) == "zer_application_dropdown"
            for row in message.components
            for component in getattr(row, "children", [])
        )

    async def publish_ticket_panel(self, guild, panel_channel, settings):
        panels = await get_ticket_panels(guild.id)
        if not panels:
            async for message in panel_channel.history(limit=100):
                if (
                    self.bot.user
                    and message.author.id == self.bot.user.id
                    and self.is_ticket_panel_message(message)
                ):
                    await register_ticket_panel(
                        guild.id,
                        panel_channel.id,
                        message.id,
                        message.created_at.astimezone(pytz.timezone(config.get_timezone(guild.id))).isoformat(),
                    )
            panels = await get_ticket_panels(guild.id)

        availability_records = await get_staff_availability(guild.id)
        available_staff = sum(
            1
            for record in availability_records
            if record["status"] == "Available"
            and (member := guild.get_member(record["user_id"])) is not None
            and is_staff(member)
            and member.status not in {discord.Status.offline, discord.Status.invisible}
        )
        panel_embed = ticket_panel(
            self.bot,
            guild=guild,
            available_staff=available_staff,
            response_time=estimate_response_time(available_staff),
        )
        refreshed = 0
        for panel in panels:
            channel = guild.get_channel(panel["channel_id"])
            if not isinstance(channel, discord.TextChannel):
                await remove_ticket_panel(guild.id, panel["message_id"])
                continue
            try:
                message = await channel.fetch_message(panel["message_id"])
            except discord.NotFound:
                await remove_ticket_panel(guild.id, panel["message_id"])
                continue
            await message.edit(
                embed=panel_embed,
                view=TicketPanel(options_list=settings["TICKET_OPTIONS"]),
            )
            refreshed += 1

        if refreshed:
            return refreshed

        panel_message = await panel_channel.send(
            embed=panel_embed,
            view=TicketPanel(options_list=settings["TICKET_OPTIONS"]),
        )
        await register_ticket_panel(
            guild.id,
            panel_channel.id,
            panel_message.id,
            datetime.now(pytz.timezone(config.get_timezone(guild.id))).isoformat(),
        )
        return 1

    async def configure_server(self, guild, staff_role, ticket_types):
        current = dict(
            config.GUILDS.get(guild.id)
            or config.normalize_guild_config(guild.id, {"NAME": guild.name})
        )
        requested_role = (
            staff_role if staff_role and staff_role != guild.default_role else None
        )
        role_will_be_created = (
            requested_role is None
            and guild.get_role(current.get("MOD_ROLE", 0)) is None
        )
        missing_permissions = setup_permission_report(
            guild, needs_role_creation=role_will_be_created
        )
        if missing_permissions:
            return None, missing_permissions

        staff_role = await self.resolve_staff_role(guild, staff_role, current)
        bot_member = guild.me
        private_overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            staff_role: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            ),
            bot_member: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                read_message_history=True,
            ),
        }
        panel_overwrites = {
            guild.default_role: discord.PermissionOverwrite(
                view_channel=True, send_messages=False, read_message_history=True
            ),
            staff_role: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            ),
            bot_member: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_messages=True,
                read_message_history=True,
            ),
        }

        ticket_category = await self.ensure_category(
            guild,
            current.get("TICKET_CATEGORY_ID", 0),
            f"{config.BOT_NAME} Tickets",
            private_overwrites,
        )
        archive_category = await self.ensure_category(
            guild,
            current.get("TICKET_ARCHIVE_CATEGORY_ID", 0),
            f"{config.BOT_NAME} Archive",
            private_overwrites,
        )
        panel_category = await self.ensure_category(
            guild,
            0,
            "ticket-system",
            panel_overwrites,
        )
        panel_channel = await self.ensure_text_channel(
            guild,
            current.get("TICKET_PANEL_CHANNEL_ID", 0),
            "ticket",
            panel_category,
            panel_overwrites,
            f"{config.BOT_NAME} public ticket portal",
        )
        log_channel = await self.ensure_text_channel(
            guild,
            current.get("LOG_CHANNEL_ID", 0),
            "ticket-logs",
            archive_category,
            private_overwrites,
            f"{config.BOT_NAME} staff logs",
        )

        await ticket_category.set_permissions(
            guild.default_role, view_channel=False, reason=f"{config.BOT_NAME} setup"
        )
        await archive_category.set_permissions(
            guild.default_role, view_channel=False, reason=f"{config.BOT_NAME} setup"
        )
        await panel_category.set_permissions(
            guild.default_role,
            view_channel=True,
            send_messages=False,
            read_message_history=True,
            reason=f"{config.BOT_NAME} setup",
        )
        if (
            panel_channel.name != "ticket"
            or panel_channel.category_id != panel_category.id
        ):
            await panel_channel.edit(
                name="ticket",
                category=panel_category,
                reason=f"{config.BOT_NAME} panel organization",
            )
        await panel_channel.set_permissions(
            guild.default_role,
            view_channel=True,
            send_messages=False,
            read_message_history=True,
            reason=f"{config.BOT_NAME} setup",
        )
        managed_channels = [
            ticket_category,
            archive_category,
            panel_category,
            panel_channel,
            log_channel,
            *ticket_category.channels,
            *archive_category.channels,
            *panel_category.channels,
        ]
        old_staff_role = guild.get_role(current.get("MOD_ROLE", 0))
        for managed_channel in dict.fromkeys(managed_channels):
            await managed_channel.set_permissions(
                staff_role,
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                reason=f"{config.BOT_NAME} staff configuration",
            )
            if old_staff_role and old_staff_role.id != staff_role.id:
                await managed_channel.set_permissions(
                    old_staff_role,
                    overwrite=None,
                    reason=f"{config.BOT_NAME} staff role replacement",
                )

        current.update(
            {
                "NAME": guild.name,
                "TICKET_CATEGORY_ID": ticket_category.id,
                "TICKET_PANEL_CHANNEL_ID": panel_channel.id,
                "TICKET_ARCHIVE_CATEGORY_ID": archive_category.id,
                "LOG_CHANNEL_ID": log_channel.id,
                "OWNER_ROLES": [staff_role.id],
                "MOD_ROLE": staff_role.id,
                "TRIAL_MOD_ROLE": staff_role.id,
                "WARN_HISTORY_ROLE_ID": staff_role.id,
                "TICKET_OPTIONS": parse_ticket_options(ticket_types)
                if ticket_types is not None
                else current.get("TICKET_OPTIONS", config.DEFAULT_TICKET_OPTIONS),
                "SETUP_COMPLETE": True,
                "WELCOME_SENT": True,
            }
        )
        settings = await save_guild_settings(guild.id, current)

        await self.publish_ticket_panel(guild, panel_channel, settings)
        return settings, []

    @setup_group.command(
        name="start", description="Automatically configure the complete ticket system"
    )
    @app_commands.describe(
        staff_role="Existing role that should manage tickets, or leave empty to create one",
        ticket_types="Optional comma-separated ticket types",
    )
    async def setup_start(
        self,
        interaction: discord.Interaction,
        staff_role: discord.Role | None = None,
        ticket_types: app_commands.Range[str, 2, 500] | None = None,
    ):
        if not await self.require_setup_admin(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            settings, missing_permissions = await self.configure_server(
                interaction.guild, staff_role, ticket_types
            )
        except discord.Forbidden as error:
            reference = log_exception(
                "ONBOARDING",
                error,
                guild=interaction.guild,
                user=interaction.user,
                context="Automatic setup forbidden",
            )
            await interaction.followup.send(
                embed=error_embed(
                    f"Automatic setup was blocked by Discord permissions. Error reference: `{reference}`"
                ),
                ephemeral=True,
            )
            return
        except discord.HTTPException as error:
            reference = log_exception(
                "ONBOARDING",
                error,
                guild=interaction.guild,
                user=interaction.user,
                context="Automatic setup failed",
            )
            await interaction.followup.send(
                embed=error_embed(
                    f"Automatic setup could not be completed. Error reference: `{reference}`"
                ),
                ephemeral=True,
            )
            return

        if missing_permissions:
            await interaction.followup.send(
                embed=error_embed(
                    "Setup cannot continue until the bot receives these permissions:\n"
                    + "\n".join(f"- {name}" for name in missing_permissions)
                ),
                ephemeral=True,
            )
            return

        log_interaction(
            interaction.user,
            "setup start",
            interaction.channel,
            details=f"Guild: {interaction.guild.id}",
        )
        embed = discord.Embed(
            title="Ticket System Ready",
            description="The server is fully configured and the ticket panel is now available.",
            color=0x2ECC71,
        )
        embed.add_field(
            name="Ticket Panel",
            value=f"<#{settings['TICKET_PANEL_CHANNEL_ID']}>",
            inline=True,
        )
        embed.add_field(
            name="Ticket Category",
            value=f"<#{settings['TICKET_CATEGORY_ID']}>",
            inline=True,
        )
        embed.add_field(
            name="Archive Category",
            value=f"<#{settings['TICKET_ARCHIVE_CATEGORY_ID']}>",
            inline=True,
        )
        embed.add_field(
            name="Logging Channel",
            value=f"<#{settings['LOG_CHANNEL_ID']}>",
            inline=True,
        )
        embed.add_field(
            name="Staff Role", value=f"<@&{settings['MOD_ROLE']}>", inline=True
        )
        embed.add_field(
            name="Ticket Types",
            value="\n".join(settings["TICKET_OPTIONS"]),
            inline=False,
        )
        embed.set_footer(text=f"{config.BOT_NAME} | Setup Complete")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @setup_group.command(
        name="status", description="Check configuration and required permissions"
    )
    async def setup_status(self, interaction: discord.Interaction):
        if not await self.require_setup_admin(interaction):
            return
        settings = config.GUILDS.get(interaction.guild.id)
        missing_permissions = setup_permission_report(interaction.guild)
        resource_issues = resource_report(interaction.guild, settings)
        embed = discord.Embed(
            title="Setup Status",
            color=0x2ECC71
            if not missing_permissions and not resource_issues
            else 0xF0B232,
        )
        embed.add_field(
            name="Configuration",
            value="Complete"
            if settings and settings.get("SETUP_COMPLETE")
            else "Not complete",
            inline=True,
        )
        embed.add_field(
            name="Permissions",
            value="Ready" if not missing_permissions else "Attention required",
            inline=True,
        )
        embed.add_field(
            name="Resources",
            value="Ready" if not resource_issues else "Attention required",
            inline=True,
        )
        if settings:
            embed.add_field(
                name="Ticket Panel",
                value=f"<#{settings['TICKET_PANEL_CHANNEL_ID']}>"
                if settings["TICKET_PANEL_CHANNEL_ID"]
                else "Not configured",
                inline=False,
            )
            embed.add_field(
                name="Staff Role",
                value=f"<@&{settings['MOD_ROLE']}>"
                if settings["MOD_ROLE"]
                else "Not configured",
                inline=False,
            )
            embed.add_field(
                name="Delegated Setup Administrators",
                value=str(len(settings.get("SETUP_ADMIN_USERS", []))),
                inline=False,
            )
            embed.add_field(
                name="Automatic Ticket Assignment",
                value="Enabled" if settings.get("AUTO_ASSIGN_TICKETS") else "Disabled",
                inline=False,
            )
        if missing_permissions:
            embed.add_field(
                name="Missing Permissions",
                value="\n".join(missing_permissions),
                inline=False,
            )
        if resource_issues:
            embed.add_field(
                name="Resource Issues", value="\n".join(resource_issues), inline=False
            )
            embed.add_field(
                name="Recommended Action",
                value="Run `/setup repair` after resolving any missing permissions.",
                inline=False,
            )
        embed.set_footer(text=f"{config.BOT_NAME} | Configuration Check")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @setup_group.command(
        name="autoassign",
        description="Enable or disable automatic assignment to available staff",
    )
    @app_commands.describe(
        enabled="Whether new tickets should be assigned automatically"
    )
    async def setup_autoassign(self, interaction: discord.Interaction, enabled: bool):
        if not await self.require_setup_admin(interaction):
            return
        current = dict(config.GUILDS.get(interaction.guild.id, {}))
        if not current.get("SETUP_COMPLETE"):
            await interaction.response.send_message(
                embed=error_embed(
                    "Run `/setup start` before changing assignment settings."
                ),
                ephemeral=True,
            )
            return
        current["AUTO_ASSIGN_TICKETS"] = enabled
        await save_guild_settings(interaction.guild.id, current)
        embed = discord.Embed(
            title="Automatic Assignment Updated",
            description=(
                "New tickets will be assigned to an available staff member with the lowest active workload."
                if enabled
                else "New tickets will remain unclaimed until an authorized staff member accepts them."
            ),
            color=discord.Color.green() if enabled else discord.Color.orange(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Status", value="Enabled" if enabled else "Disabled")
        embed.add_field(
            name="Availability Source",
            value="Staff availability records managed by the bot",
            inline=False,
        )
        embed.set_footer(text=f"{config.BOT_NAME} | Ticket Assignment")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @setup_group.command(
        name="staff", description="Change the role that can access and manage tickets"
    )
    @app_commands.describe(staff_role="Role that should manage tickets")
    async def setup_staff(
        self, interaction: discord.Interaction, staff_role: discord.Role
    ):
        if not await self.require_setup_admin(interaction):
            return
        if staff_role == interaction.guild.default_role:
            await interaction.response.send_message(
                embed=error_embed(
                    "The everyone role cannot be used as the staff role."
                ),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            settings, missing_permissions = await self.configure_server(
                interaction.guild, staff_role, None
            )
        except discord.HTTPException as error:
            reference = log_exception(
                "ONBOARDING",
                error,
                guild=interaction.guild,
                user=interaction.user,
                context="Staff role update failed",
            )
            await interaction.followup.send(
                embed=error_embed(
                    f"The staff role could not be updated. Error reference: `{reference}`"
                ),
                ephemeral=True,
            )
            return
        if missing_permissions:
            await interaction.followup.send(
                embed=error_embed(
                    "The staff role cannot be updated until these permissions are granted:\n"
                    + "\n".join(f"- {name}" for name in missing_permissions)
                ),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=success_embed(
                f"The staff role is now <@&{settings['MOD_ROLE']}>. Existing managed ticket resources and the registered panel were updated."
            ),
            ephemeral=True,
        )

    @setup_group.command(
        name="tickets", description="Change the ticket types shown in the panel"
    )
    @app_commands.describe(
        ticket_types="Comma-separated ticket types, with a maximum of ten"
    )
    async def setup_tickets(
        self,
        interaction: discord.Interaction,
        ticket_types: app_commands.Range[str, 2, 500],
    ):
        if not await self.require_setup_admin(interaction):
            return
        current = config.GUILDS.get(interaction.guild.id)
        if not current or not current.get("SETUP_COMPLETE"):
            await interaction.response.send_message(
                embed=error_embed("Run `/setup start` before changing ticket types."),
                ephemeral=True,
            )
            return
        staff_role = interaction.guild.get_role(current.get("MOD_ROLE", 0))
        await interaction.response.defer(ephemeral=True)
        try:
            settings, missing_permissions = await self.configure_server(
                interaction.guild, staff_role, ticket_types
            )
        except discord.HTTPException as error:
            reference = log_exception(
                "ONBOARDING",
                error,
                guild=interaction.guild,
                user=interaction.user,
                context="Ticket type update failed",
            )
            await interaction.followup.send(
                embed=error_embed(
                    f"Ticket types could not be updated. Error reference: `{reference}`"
                ),
                ephemeral=True,
            )
            return
        if missing_permissions:
            await interaction.followup.send(
                embed=error_embed(
                    "Ticket types cannot be updated until these permissions are granted:\n"
                    + "\n".join(f"- {name}" for name in missing_permissions)
                ),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=success_embed(
                "Ticket types updated successfully:\n"
                + "\n".join(f"- {name}" for name in settings["TICKET_OPTIONS"])
            ),
            ephemeral=True,
        )

    @setup_group.command(
        name="admins", description="List members with delegated setup access"
    )
    async def setup_admins(self, interaction: discord.Interaction):
        if not await self.require_setup_admin(interaction):
            return
        settings = config.GUILDS.get(interaction.guild.id, {})
        admin_ids = settings.get("SETUP_ADMIN_USERS", [])
        value = (
            "\n".join(f"<@{user_id}> (`{user_id}`)" for user_id in admin_ids)
            if admin_ids
            else "No delegated setup administrators."
        )
        embed = discord.Embed(
            title="Setup Administrators",
            description=value,
            color=0x5865F2,
        )
        embed.add_field(
            name="Permanent Access",
            value="The server owner and members with Discord Administrator permission always have setup access.",
            inline=False,
        )
        embed.set_footer(text=f"{config.BOT_NAME} | Access Management")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @add_group.command(
        name="admin", description="Allow a member to configure the ticket system"
    )
    @app_commands.describe(
        member="Select a server member by username",
        user_id="Alternatively enter the member's Discord user ID",
    )
    async def add_admin(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
        user_id: app_commands.Range[str, 17, 20] | None = None,
    ):
        if not await self.require_admin_manager(interaction):
            return
        target = await self.resolve_admin_member(interaction.guild, member, user_id)
        if target is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "Select a valid server member or enter a valid Discord user ID."
                ),
                ephemeral=True,
            )
            return
        if target.bot:
            await interaction.response.send_message(
                embed=error_embed("Bot accounts cannot be setup administrators."),
                ephemeral=True,
            )
            return
        added, settings = await add_setup_admin(interaction.guild.id, target.id)
        if not added:
            await interaction.response.send_message(
                embed=error_embed(
                    f"{target.mention} already has delegated setup access."
                ),
                ephemeral=True,
            )
            return
        log_interaction(
            interaction.user,
            "add admin",
            interaction.channel,
            details=f"Target: {target.id}",
        )
        embed = discord.Embed(
            title="Setup Administrator Added",
            description=f"{target.mention} can now configure {interaction.guild.name} with all `/setup` commands.",
            color=0x2ECC71,
        )
        embed.add_field(name="Member", value=f"{target} (`{target.id}`)", inline=False)
        embed.add_field(
            name="Delegated Administrators",
            value=str(len(settings["SETUP_ADMIN_USERS"])),
            inline=False,
        )
        embed.set_footer(text=f"{config.BOT_NAME} | Access Management")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @remove_group.command(
        name="admin", description="Remove a member's delegated setup access"
    )
    @app_commands.describe(
        member="Select a server member by username",
        user_id="Alternatively enter the member's Discord user ID",
    )
    async def remove_admin(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
        user_id: app_commands.Range[str, 17, 20] | None = None,
    ):
        if not await self.require_admin_manager(interaction):
            return
        target = await self.resolve_admin_member(interaction.guild, member, user_id)
        if target is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "Select a valid server member or enter a valid Discord user ID."
                ),
                ephemeral=True,
            )
            return
        removed, settings = await remove_setup_admin(interaction.guild.id, target.id)
        if not removed:
            await interaction.response.send_message(
                embed=error_embed(
                    f"{target.mention} does not have delegated setup access."
                ),
                ephemeral=True,
            )
            return
        log_interaction(
            interaction.user,
            "remove admin",
            interaction.channel,
            details=f"Target: {target.id}",
        )
        embed = discord.Embed(
            title="Setup Administrator Removed",
            description=f"{target.mention} can no longer use setup commands unless Discord permissions independently grant access.",
            color=0xED4245,
        )
        embed.add_field(name="Member", value=f"{target} (`{target.id}`)", inline=False)
        embed.add_field(
            name="Delegated Administrators",
            value=str(len(settings["SETUP_ADMIN_USERS"])),
            inline=False,
        )
        embed.set_footer(text=f"{config.BOT_NAME} | Access Management")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @setup_group.command(
        name="repair",
        description="Recreate missing ticket resources and publish a fresh panel",
    )
    async def setup_repair(self, interaction: discord.Interaction):
        if not await self.require_setup_admin(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        current = config.GUILDS.get(interaction.guild.id, {})
        staff_role = interaction.guild.get_role(current.get("MOD_ROLE", 0))
        try:
            settings, missing_permissions = await self.configure_server(
                interaction.guild, staff_role, None
            )
        except discord.HTTPException as error:
            reference = log_exception(
                "ONBOARDING",
                error,
                guild=interaction.guild,
                user=interaction.user,
                context="Setup repair failed",
            )
            await interaction.followup.send(
                embed=error_embed(f"Repair failed. Error reference: `{reference}`"),
                ephemeral=True,
            )
            return
        if missing_permissions:
            await interaction.followup.send(
                embed=error_embed(
                    "Repair requires these permissions:\n"
                    + "\n".join(f"- {name}" for name in missing_permissions)
                ),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=success_embed(
                f"Configuration repaired successfully. A fresh panel was published in <#{settings['TICKET_PANEL_CHANNEL_ID']}>."
            ),
            ephemeral=True,
        )

    @setup_group.command(
        name="reset",
        description="Reset bot configuration without deleting Discord channels",
    )
    async def setup_reset(self, interaction: discord.Interaction):
        if not await self.require_setup_admin(interaction):
            return
        embed = discord.Embed(
            title="Confirm Configuration Reset",
            description="This clears the stored configuration and panel records. Channels and ticket history stay untouched.",
            color=0xED4245,
        )
        await interaction.response.send_message(
            embed=embed,
            view=ResetSetupView(interaction.user.id, interaction.guild.id),
            ephemeral=True,
        )

    @app_commands.command(
        name="help", description="Open the interactive command and workflow guide"
    )
    async def help_command(self, interaction: discord.Interaction):
        embed = help_center_embed(self.bot, "overview", interaction.guild)
        await interaction.response.send_message(
            embed=embed,
            view=HelpCenterView(interaction.user.id),
        )

    @app_commands.command(name="invite", description="Get the bot installation link")
    async def invite_command(self, interaction: discord.Interaction):
        client_id = self.bot.user.id if self.bot.user else self.bot.application_id
        if not client_id:
            await interaction.response.send_message(
                embed=error_embed("The installation link is not available right now."),
                ephemeral=True,
            )
            return
        install_url = discord.utils.oauth_url(
            client_id,
            permissions=public_install_permissions(),
            scopes=("bot", "applications.commands"),
        )
        await interaction.response.send_message(
            embed=build(
                f"Install {config.BOT_NAME}",
                f"[Add the bot to your server]({install_url}), then run `/setup start`.",
                fields=(
                    (
                        "Permissions",
                        "Channels, roles, embeds, attachments, message history and the "
                        "moderation actions you enable. Administrator is never requested.",
                        False,
                    ),
                ),
                footer="Installation",
                timestamp=False,
            ),
            ephemeral=True,
        )

    @app_commands.command(name="privacy", description="Show what data the bot stores")
    async def privacy_command(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            embed=build(
                "Data and Privacy",
                "The bot stores only what tickets and moderation need, separately for "
                "each server.",
                fields=(
                    (
                        "Stored",
                        "Server settings, Discord IDs, ticket records and forms, moderation "
                        "cases, approvals, appeals, staff availability and error references.",
                        False,
                    ),
                    (
                        "Ticket Content",
                        "Messages are read only to build transcripts and detect inactivity.",
                        False,
                    ),
                    (
                        "Risk Levels",
                        "Calculated on request from this server's records. "
                        "They never punish anyone automatically.",
                        False,
                    ),
                    (
                        "Your Control",
                        "Administrators can clear the configuration with `/setup reset`.",
                        False,
                    ),
                    ("Links", resource_links(), False),
                ),
                footer="Privacy",
                timestamp=False,
            ),
            ephemeral=True,
        )


async def setup(bot):
    await bot.add_cog(Onboarding(bot))
