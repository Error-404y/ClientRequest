import asyncio

import discord
from discord.ui import Select

import config
from utils import ticket_lifecycle
from utils.embeds import SUCCESS, build
from utils.embeds import error as error_embed
from utils.embeds import success as success_embed
from utils.logger import log_exception, log_interaction, log_ticket
from utils.ticket_database import get_ticket_form
from views.base import ReliableModal, ReliableView


class CustomTicketModal(ReliableModal):
    def __init__(self, dropdown, application, questions):
        super().__init__(title=f"{application[:36]} Request")
        self.dropdown = dropdown
        self.application = application
        self.inputs = []
        for question in questions:
            item = discord.ui.TextInput(
                label=question["label"],
                style=discord.TextStyle.paragraph,
                required=bool(question["required"]),
                max_length=1000,
            )
            self.inputs.append(item)
            self.add_item(item)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True)
        responses = [
            {"question": item.label, "answer": str(item.value).strip() or "Not provided"}
            for item in self.inputs
        ]
        await self.dropdown.create_with_lock(interaction, self.application, responses)


class ApplicationDropdown(Select):
    def __init__(self, options_list=None):
        options = [
            discord.SelectOption(label=option, value=option)
            for option in (options_list or config.DEFAULT_TICKET_OPTIONS)
        ]
        super().__init__(
            placeholder="Select a ticket type",
            options=options,
            custom_id="zer_application_dropdown",
        )

    async def callback(self, interaction):
        if interaction.guild is None:
            await interaction.response.send_message(
                embed=error_embed("Tickets can only be opened inside a server."),
                ephemeral=True,
            )
            return
        application = self.values[0]
        custom_form = await get_ticket_form(interaction.guild.id, application)
        if custom_form and custom_form["questions"]:
            await interaction.response.send_modal(
                CustomTicketModal(self, application, custom_form["questions"])
            )
            return
        await interaction.response.defer(ephemeral=True)
        await self.create_with_lock(interaction, application, [])

    async def create_with_lock(self, interaction, application, form_response):
        locks = getattr(interaction.client, "ticket_creation_locks", None)
        if locks is None:
            locks = interaction.client.ticket_creation_locks = {}
        key = (interaction.guild.id, interaction.user.id)
        entry = locks.setdefault(key, {"lock": asyncio.Lock(), "users": 0})
        entry["users"] += 1
        try:
            async with entry["lock"]:
                await self.create_ticket(interaction, application, form_response)
        finally:
            entry["users"] -= 1
            if entry["users"] == 0 and locks.get(key) is entry:
                locks.pop(key, None)

    async def create_ticket(self, interaction, application, form_response=None):
        user = interaction.user
        guild = interaction.guild
        if not config.is_guild_configured(guild.id):
            await interaction.followup.send(
                embed=error_embed("This server has not finished `/setup start` yet."),
                ephemeral=True,
            )
            return
        log_interaction(
            user,
            "zer_application_dropdown",
            interaction.channel,
            details=f"Selected Application: {application}",
        )
        try:
            existing = await ticket_lifecycle.existing_ticket_channel(
                guild, user.id, application
            )
            if existing is not None:
                log_ticket("Creation Aborted (Duplicate Ticket)", existing, user)
                await interaction.followup.send(
                    embed=error_embed(
                        f"You already have an open {application} ticket: {existing.mention}"
                    ),
                    ephemeral=True,
                )
                return
            recent = await ticket_lifecycle.recent_closed_ticket(
                guild, user.id, application
            )
            if recent is not None and await ticket_lifecycle.reopen_ticket_channel(
                recent, user, interaction.client
            ):
                await interaction.followup.send(
                    embed=success_embed(
                        f"Your recent {application} ticket was reopened: {recent.mention}",
                        title="Ticket Reopened",
                    ),
                    ephemeral=True,
                )
                return
            channel, ticket_uuid = await ticket_lifecycle.open_ticket(
                guild, user, application, form_response, interaction.client
            )
        except ticket_lifecycle.TicketError as error:
            await interaction.followup.send(
                embed=error_embed(error.user_message()), ephemeral=True
            )
            return
        except Exception as error:
            reference = log_exception(
                "TICKET",
                error,
                guild=guild,
                channel=interaction.channel,
                user=user,
                context=f"Ticket creation failed for {application}",
            )
            await interaction.followup.send(
                embed=error_embed(
                    f"The ticket could not be created. Error reference: `{reference}`"
                ),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=build(
                "Ticket Created",
                f"Your private ticket is ready: {channel.mention}",
                color=SUCCESS,
                fields=(("Ticket ID", f"`{ticket_uuid}`", False),),
                footer="Support",
                timestamp=False,
            ),
            ephemeral=True,
        )


class TicketPanel(ReliableView):
    def __init__(self, options_list=None):
        super().__init__(timeout=None)
        self.add_item(ApplicationDropdown(options_list=options_list))
