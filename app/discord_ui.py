import logging
import re
from datetime import datetime

import discord

from .patchmon import Host

log = logging.getLogger(__name__)


def cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def ask_embed(host: Host, summary: str, reminder: bool = False, guest=None) -> discord.Embed:
    title = ("⏰ Påminnelse: " if reminder else "🔁 ") + f"{host.friendly_name} behöver startas om"
    e = discord.Embed(title=cut(title, 256), description=cut(summary, 1500), color=discord.Color.orange())
    e.add_field(name="Host", value=cut(f"{host.hostname} ({host.ip})", 200), inline=True)
    e.add_field(name="OS", value=cut(host.os or "?", 200), inline=True)
    e.add_field(name="Uppdateringar", value=f"{host.updates_count} ({host.security_updates_count} säkerhet)",
                inline=True)
    if guest:
        e.add_field(name="Startas om i Proxmox", value=cut(guest.label, 200), inline=False)
    e.set_footer(text=f"PatchMon-id {host.id}")
    return e


def patch_embed(host: Host, run_at: str, dry_run: bool = False) -> discord.Embed:
    title = ("🧪 [DRY_RUN] Skulle patcha " if dry_run else "🩹 Patchar ") + host.friendly_name
    e = discord.Embed(title=cut(title, 256), color=discord.Color.blue())
    e.add_field(name="Uppdateringar", value=f"{host.updates_count} ({host.security_updates_count} säkerhet)",
                inline=True)
    e.add_field(name="OS", value=cut(host.os or "?", 200), inline=True)
    if run_at:
        e.add_field(name="Körs (enligt PatchMon-policy)", value=run_at, inline=False)
    e.set_footer(text=f"PatchMon-id {host.id}")
    return e


def status_embed(old: discord.Embed | None, text: str, color: discord.Color) -> discord.Embed:
    e = old.copy() if old else discord.Embed()
    e.color = color
    e.add_field(name="Status", value=cut(text, 1000), inline=False)
    return e


def unmanaged_embed(host: Host, excluded: bool = False) -> discord.Embed:
    why = ("Hosten är undantagen (EXCLUDE_HOSTS eller PDM själv) – boten kan inte starta den igen "
           "efter shutdown. Starta om manuellt." if excluded else
           "Hittar ingen unik VM/LXC i Proxmox med samma namn, så boten kan inte starta om "
           "den. Gör det manuellt eller ge gästen samma namn som i PatchMon.")
    return discord.Embed(
        title=cut(f"ℹ️ {host.friendly_name} behöver startas om", 256),
        description=why,
        color=discord.Color.light_grey())


def ts(epoch: float) -> str:
    return f"<t:{int(epoch)}:f>"


class RebootButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"aipatch:(?P<action>approve|decline):(?P<host_id>[\w-]+)"):
    def __init__(self, action: str, host_id: str):
        style = discord.ButtonStyle.success if action == "approve" else discord.ButtonStyle.danger
        label = "Approve" if action == "approve" else "Decline"
        super().__init__(discord.ui.Button(label=label, style=style,
                                           custom_id=f"aipatch:{action}:{host_id}"))
        self.action = action
        self.host_id = host_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(match["action"], match["host_id"])

    async def callback(self, interaction: discord.Interaction):
        try:
            await interaction.client.on_reboot_button(interaction, self.action, self.host_id)
        except Exception as e:
            log.exception("Knapp %s för %s misslyckades", self.action, self.host_id)
            msg = f"⚠️ Något gick fel: {type(e).__name__}: {e}"[:1900]
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)


def ask_view(host_id: str) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(RebootButton("approve", host_id))
    v.add_item(RebootButton("decline", host_id))
    return v


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")
