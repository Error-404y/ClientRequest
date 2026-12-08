import discord

from utils.embeds import build
from utils.embeds import error as error_embed
from utils.governance import approval_queued_embed, queue_moderation_approval
from utils.logger import log_exception, log_interaction
from utils.moderation import ACTIONS, case_embed, perform_action, target_id_of
from utils.permissions import can_ban, can_kick, can_moderate_target
from views.base import ReliableView

PERMISSIONS = {"BAN": can_ban, "UNBAN": can_ban, "KICK": can_kick}


def confirm_embed(action, target_name, reason):
    meta = ACTIONS[action]
    return build(
        f"Confirm {meta['label']}",
        f"{meta['label']} **{target_name}**?",
        color=meta["color"],
        fields=(("Reason", reason or "No reason given", False),),
        footer="Moderation",
        timestamp=False,
    )


class ModerationConfirm(ReliableView):
    def __init__(self, action, author_id, target, target_name, reason=None):
        super().__init__(timeout=120)
        self.action = action
        self.author_id = author_id
        self.target = target
        self.target_name = target_name
        self.reason = " ".join(reason.split())[:400] if reason else "No reason given"

    def authorized(self, interaction):
        return interaction.user.id == self.author_id and PERMISSIONS[self.action](
            interaction.user
        )

    async def deny(self, interaction, message):
        embed = error_embed(message)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        log_interaction(
            interaction.user,
            f"{self.action.lower()}_confirm",
            interaction.channel,
            details=f"Target: {self.target_name}",
        )
        if not self.authorized(interaction):
            await self.deny(interaction, "Only the moderator who started this action can confirm it.")
            return
        if self.action != "UNBAN" and not can_moderate_target(interaction.user, self.target):
            await self.deny(interaction, "You cannot moderate yourself, the server owner or a member with an equal or higher role.")
            return
        if self.action == "KICK" and not isinstance(self.target, discord.Member):
            await self.deny(interaction, "That user is not in the server.")
            return
        target_id = target_id_of(self.target)
        if not target_id:
            await self.deny(interaction, "The target could not be resolved anymore.")
            return
        await interaction.response.defer()
        try:
            approval = await queue_moderation_approval(
                interaction.client,
                interaction.guild,
                interaction.user,
                self.action,
                target_id,
                self.target_name,
                self.reason,
            )
        except RuntimeError as error:
            await self.deny(interaction, str(error))
            return
        if approval:
            await interaction.edit_original_response(
                embed=approval_queued_embed(approval), view=None
            )
            return
        try:
            uuid, dm_sent = await perform_action(
                interaction.guild,
                interaction.user,
                self.action,
                self.target,
                self.target_name,
                self.reason,
            )
        except discord.NotFound:
            await self.deny(interaction, f"**{self.target_name}** is not banned.")
            return
        except discord.Forbidden:
            await self.deny(interaction, "I am missing permissions or my role is below the target.")
            return
        except Exception as error:
            reference = log_exception(
                "MODERATION",
                error,
                guild=interaction.guild,
                channel=interaction.channel,
                user=interaction.user,
                context=f"{self.action} failed for {self.target_name}",
            )
            await self.deny(interaction, f"The action failed. Error reference: `{reference}`")
            return
        await interaction.edit_original_response(
            embed=case_embed(
                self.action,
                self.target,
                self.target_name,
                interaction.user,
                self.reason,
                uuid,
                dm_sent=None if self.action == "UNBAN" else dm_sent,
            ),
            view=None,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        log_interaction(
            interaction.user,
            f"{self.action.lower()}_cancel",
            interaction.channel,
            details=f"Target: {self.target_name}",
        )
        if not self.authorized(interaction):
            await self.deny(interaction, "Only the moderator who started this action can cancel it.")
            return
        await interaction.response.edit_message(
            embed=build(
                f"{ACTIONS[self.action]['label']} Cancelled",
                f"No action was taken against **{self.target_name}**.",
                footer="Moderation",
                timestamp=False,
            ),
            view=None,
        )
