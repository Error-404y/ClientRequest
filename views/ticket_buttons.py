import asyncio

import discord

from cogs.transcript import create_transcript
from utils import ticket_lifecycle
from utils.embeds import DANGER, PRIMARY, SUCCESS, WARNING, build, member_notice
from utils.embeds import error as error_embed
from utils.embeds import success as success_embed
from utils.logger import log_exception, log_interaction, log_ticket
from utils.members import owner_from_topic
from utils.permissions import can_setup, is_staff
from utils.ticket_database import (
    get_ticket_owner,
    set_ticket_priority,
    toggle_ticket_claim,
)
from views.base import ReliableModal, ReliableView

PRIORITY_COLORS = {"Low": SUCCESS, "Medium": PRIMARY, "High": DANGER}


async def deny(interaction, message):
    embed = error_embed(message)
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def set_enabled(view, interaction, enabled):
    for item in view.children:
        item.disabled = not enabled
    if interaction.message is None:
        return
    try:
        await interaction.message.edit(view=view)
    except discord.HTTPException as error:
        log_exception(
            "VIEW",
            error,
            guild=interaction.guild,
            channel=interaction.channel,
            user=interaction.user,
            context="Ticket controls could not be updated",
        )


class CloseTicketModal(ReliableModal, title="Close Ticket"):
    reason = discord.ui.TextInput(
        label="Reason",
        placeholder="Why is this ticket being closed?",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=500,
    )

    def __init__(self, controls):
        super().__init__()
        self.controls = controls

    async def on_submit(self, interaction):
        if not is_staff(interaction.user):
            await deny(interaction, "You no longer have permission to close this ticket.")
            return
        log_interaction(
            interaction.user,
            "CloseTicketModal",
            interaction.channel,
            details=f"Reason: {self.reason.value}",
        )
        await interaction.response.defer()
        await set_enabled(self.controls, interaction, False)
        try:
            closed = await ticket_lifecycle.close_ticket_channel(
                interaction.channel,
                interaction.user,
                self.reason.value,
                interaction.client,
            )
        except Exception:
            await set_enabled(self.controls, interaction, True)
            raise
        if not closed:
            await set_enabled(self.controls, interaction, True)
            await deny(interaction, "This ticket is already closed.")


class PrioritySelectionView(ReliableView):
    def __init__(self, channel):
        super().__init__(timeout=60)
        self.channel = channel

    @discord.ui.button(label="Low", style=discord.ButtonStyle.success)
    async def set_low(self, interaction, button):
        await self.update_priority(interaction, "Low")

    @discord.ui.button(label="Medium", style=discord.ButtonStyle.primary)
    async def set_medium(self, interaction, button):
        await self.update_priority(interaction, "Medium")

    @discord.ui.button(label="High", style=discord.ButtonStyle.danger)
    async def set_high(self, interaction, button):
        await self.update_priority(interaction, "High")

    async def update_priority(self, interaction, priority):
        if not is_staff(interaction.user):
            await deny(interaction, "You no longer have permission to change the priority.")
            return
        log_interaction(
            interaction.user,
            f"priority_{priority.lower()}",
            self.channel,
            details=f"New Priority: {priority}",
        )
        if not await set_ticket_priority(self.channel.id, priority):
            await interaction.response.edit_message(
                embed=error_embed("This ticket is no longer open."), view=None
            )
            return
        await interaction.response.edit_message(
            embed=success_embed(f"Priority set to **{priority}**."), view=None
        )
        await ticket_lifecycle.channel_notice(
            self.channel,
            build(
                "Priority Updated",
                f"{interaction.user.mention} set the priority to **{priority}**.",
                color=PRIORITY_COLORS[priority],
                footer="Ticket",
            ),
        )
        owner_id = await get_ticket_owner(self.channel.id)
        await ticket_lifecycle.notify_owner(
            self.channel,
            owner_id,
            member_notice(
                interaction.guild,
                "Ticket Update",
                f"The priority of your ticket {self.channel.mention} is now **{priority}**.",
                color=PRIORITY_COLORS[priority],
            ),
            "Ticket priority",
        )


class TicketButtons(ReliableView):
    def __init__(self, claimed_by=None):
        super().__init__(timeout=None)
        button = discord.utils.get(self.children, custom_id="zer_claim")
        button.label = "Unclaim" if claimed_by else "Claim"
        button.style = (
            discord.ButtonStyle.secondary if claimed_by else discord.ButtonStyle.primary
        )

    @discord.ui.button(label="Claim", style=discord.ButtonStyle.primary, custom_id="zer_claim")
    async def claim(self, interaction, button):
        log_interaction(interaction.user, "zer_claim", interaction.channel)
        if not is_staff(interaction.user):
            await deny(interaction, "Only staff can claim tickets.")
            return
        await interaction.response.defer()
        channel = interaction.channel
        result = await toggle_ticket_claim(
            channel.id, interaction.user.id, ticket_lifecycle.now_iso(interaction.guild.id)
        )
        if result["status"] == "cooldown":
            await deny(interaction, f"Please wait {result['remaining']} seconds before changing the assignment again.")
            return
        if result["status"] in {"not_found", "not_open"}:
            await deny(interaction, "This channel is not an open ticket.")
            return

        claimed = result["status"] == "claimed"
        owner_id = owner_from_topic(channel)
        if owner_id is None:
            try:
                owner_id = await get_ticket_owner(channel.id)
            except Exception as error:
                log_exception(
                    "DATABASE",
                    error,
                    guild=interaction.guild,
                    channel=channel,
                    user=interaction.user,
                    context="Ticket owner lookup failed after a claim change",
                )
        record = {"status": "open", "claimed_by": result["claimed_by"]}
        await ticket_lifecycle.sync_controls(channel, record, message=interaction.message)
        if claimed:
            await ticket_lifecycle.announce_claim(
                channel,
                owner_id,
                interaction.user,
                interaction.client,
                f"{interaction.user.mention} is now handling this ticket.",
            )
        else:
            await ticket_lifecycle.announce_release(
                channel, owner_id, interaction.user, interaction.client
            )

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, custom_id="zer_close")
    async def close(self, interaction, button):
        log_interaction(interaction.user, "zer_close", interaction.channel)
        if not is_staff(interaction.user):
            await deny(interaction, "Only staff can close tickets.")
            return
        await interaction.response.send_modal(CloseTicketModal(self))

    @discord.ui.button(
        label="Priority", style=discord.ButtonStyle.secondary, custom_id="zer_priority"
    )
    async def set_priority(self, interaction, button):
        log_interaction(interaction.user, "zer_priority", interaction.channel)
        if not is_staff(interaction.user):
            await deny(interaction, "Only staff can change the priority.")
            return
        await interaction.response.send_message(
            embed=build(
                "Ticket Priority",
                "High priority tickets are escalated to staff every cycle until they are handled.",
                footer="Ticket",
                timestamp=False,
            ),
            view=PrioritySelectionView(interaction.channel),
            ephemeral=True,
        )


class ClosedTicketButtons(ReliableView):
    def __init__(self):
        super().__init__(timeout=None)

    async def on_error(self, interaction, error, item):
        await set_enabled(self, interaction, True)
        await super().on_error(interaction, error, item)

    @discord.ui.button(label="Reopen", style=discord.ButtonStyle.success, custom_id="zer_reopen")
    async def reopen(self, interaction, button):
        log_interaction(interaction.user, "zer_reopen", interaction.channel)
        if not is_staff(interaction.user):
            await deny(interaction, "Only staff can reopen tickets.")
            return
        await interaction.response.defer()
        await set_enabled(self, interaction, False)
        result = await ticket_lifecycle.reopen_ticket_channel(
            interaction.channel,
            interaction.user,
            interaction.client,
            source_message=interaction.message,
        )
        if result is None:
            await set_enabled(self, interaction, True)
            await deny(interaction, "This ticket is already open or no longer exists.")

    @discord.ui.button(
        label="Transcript", style=discord.ButtonStyle.primary, custom_id="zer_transcript"
    )
    async def transcript(self, interaction, button):
        log_interaction(interaction.user, "zer_transcript", interaction.channel)
        if not is_staff(interaction.user):
            await deny(interaction, "Only staff can generate transcripts.")
            return
        await interaction.response.defer(ephemeral=True)
        try:
            path = await create_transcript(interaction.channel)
            await interaction.followup.send(
                embed=success_embed("The transcript is attached."),
                file=discord.File(path),
                ephemeral=True,
            )
        except Exception as error:
            reference = log_exception(
                "TRANSCRIPT",
                error,
                guild=interaction.guild,
                channel=interaction.channel,
                user=interaction.user,
                context="Manual transcript generation failed",
            )
            await deny(interaction, f"The transcript could not be generated. Error reference: `{reference}`")

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, custom_id="zer_delete")
    async def delete(self, interaction, button):
        log_interaction(interaction.user, "zer_delete", interaction.channel)
        if not can_setup(interaction.user):
            await deny(interaction, "Only administrators can delete ticket channels.")
            return
        await interaction.response.defer(ephemeral=True)
        await set_enabled(self, interaction, False)
        await interaction.followup.send(
            embed=build(
                "Deleting Channel",
                "This channel will be deleted in 5 seconds.",
                color=WARNING,
                footer="Ticket",
                timestamp=False,
            ),
            ephemeral=True,
        )
        log_ticket("Deletion Scheduled", interaction.channel, interaction.user)
        await asyncio.sleep(5)
        try:
            await ticket_lifecycle.delete_ticket_channel(
                interaction.channel, interaction.user, interaction.client
            )
        except Exception as error:
            reference = log_exception(
                "TICKET",
                error,
                guild=interaction.guild,
                channel=interaction.channel,
                user=interaction.user,
                context="Ticket channel deletion failed",
            )
            await set_enabled(self, interaction, True)
            await deny(interaction, f"The channel could not be deleted. Error reference: `{reference}`")
