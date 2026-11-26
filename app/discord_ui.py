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


def patch_embed(host: Host, run_at: str, dry_run: bool = False, attempt: int = 1) -> discord.Embed:
    title = ("🧪 [DRY_RUN] Skulle patcha " if dry_run else "🩹 Patchar ") + host.friendly_name
    if attempt > 1:
        title += f" (försök {attempt})"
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
           "den. Koppla den med `/link`, ge gästen samma namn som i PatchMon, eller starta om manuellt.")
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


STATE_LABEL = {
    "pending": "⏳ Väntar på svar",
    "declined": "❌ Nekad",
    "rebooting": "🔄 Startar om",
    "rebooted": "✅ Omstartad, väntar på PatchMon",
    "unmanaged": "ℹ️ Kan inte startas om av boten",
}


def _names(items: list[str], n: int = 15) -> str:
    s = ", ".join(items[:n]) + (f" … (+{len(items) - n})" if len(items) > n else "")
    return cut(s or "–", 700)  # 6 listfält × 700 + övrigt < 6000 (Discords gräns per embed)


def overview_embed(*, hosts: list[Host], guests: int, remote_errors: list[str], states: list,
                   patches: list, last_poll: float | None, last_error: str, next_poll: float | None,
                   dry_run: bool, auto_patch: bool) -> discord.Embed:
    """states: HostState (ej resolved), patches: aktiva PatchState."""
    ok = not last_error and not remote_errors and last_poll
    e = discord.Embed(title="📊 aipatch status",
                      color=discord.Color.green() if ok else discord.Color.orange())
    poll = ts(last_poll) if last_poll else "aldrig (startar)"
    if next_poll:
        poll += f", nästa <t:{int(next_poll)}:R>"
    flags = f"DRY_RUN={'på' if dry_run else 'av'} · AUTO_PATCH={'på' if auto_patch else 'av'}"
    e.description = f"Senaste poll: {poll}\n{flags}"
    if last_error:
        e.add_field(name="⚠️ Senaste poll misslyckades", value=cut(last_error, 400), inline=False)
    reboot = [h for h in hosts if h.needs_reboot]
    upd = [h for h in hosts if h.updates_count]
    sec = sum(h.security_updates_count for h in hosts)
    e.add_field(name="PatchMon", value=f"{len(hosts)} hosts\n{len(reboot)} behöver omstart\n"
                f"{len(upd)} har uppdateringar ({sec} säkerhet)", inline=True)
    pdm = f"{guests} gäster"
    if remote_errors:
        pdm += f"\n⚠️ Svarar inte: {', '.join(remote_errors)}"
    e.add_field(name="PDM", value=cut(pdm, 300), inline=True)
    for state, label in STATE_LABEL.items():
        rows = [s for s in states if s.state == state]
        if not rows:
            continue
        names = [s.name + (f" (påminner {ts(s.remind_at)})" if state == "declined" and s.remind_at else "")
                 for s in rows]
        e.add_field(name=f"{label} ({len(rows)})", value=_names(names), inline=False)
    if patches:
        e.add_field(name=f"🩹 Patchning pågår ({len(patches)})",
                    value=_names([f"{p.name} ({p.status})" for p in patches]), inline=False)
    if not any(s.state in STATE_LABEL for s in states) and not patches and not last_error:
        e.add_field(name="Läge", value="Inget att göra just nu 👍", inline=False)
    e.set_footer(text="/status host:<namn> för detaljer")
    return e


def host_embed(host: Host, state, patch, guest, excluded: bool, events: list,
               linked: bool = False) -> discord.Embed:
    e = discord.Embed(title=cut(f"🖥️ {host.friendly_name}", 256), color=discord.Color.blurple())
    e.add_field(name="Host", value=cut(f"{host.hostname} ({host.ip or '?'})", 200), inline=True)
    e.add_field(name="OS", value=cut(host.os or "?", 200), inline=True)
    e.add_field(name="Uppdateringar", value=f"{host.updates_count} ({host.security_updates_count} säkerhet)",
                inline=True)
    e.add_field(name="Behöver omstart", value="Ja" if host.needs_reboot else "Nej", inline=True)
    if excluded:
        g = "Undantagen (EXCLUDE_HOSTS / PDM)"
    else:
        g = guest.label if guest else "Ingen unik VM/LXC i PDM – koppla med /link"
        if linked:
            g = (guest.label if guest else "Kopplad gäst finns inte i PDM") + " (manuell koppling)"
    e.add_field(name="Proxmox", value=cut(g, 200), inline=True)
    if state and state.state != "resolved":
        s = STATE_LABEL.get(state.state, state.state)
        if state.remind_at and state.state in ("declined", "rebooted"):
            s += f" – {ts(state.remind_at)}"
        e.add_field(name="Omstart", value=s, inline=False)
    if patch:
        e.add_field(name="Senaste patchning", value=f"{patch.status} {ts(patch.triggered_at)}", inline=False)
    if events:
        lines = [f"{ts(r['ts'])} {r['action']}" + (f" ({r['actor']})" if r["actor"] else "")
                 + (f": {cut(r['detail'], 80)}" if r["detail"] else "") for r in events]
        e.add_field(name="Historik", value=cut("\n".join(lines), 1000), inline=False)
    e.set_footer(text=f"PatchMon-id {host.id}")
    return e


def reboots_embed(rows: list, last_poll: float | None) -> discord.Embed:
    """rows: (Host, HostState|None, Guest|None, excluded) för hosts med needs_reboot."""
    e = discord.Embed(title=f"🔁 Behöver omstart ({len(rows)})",
                      color=discord.Color.orange() if rows else discord.Color.green())
    if not rows:
        e.description = "Ingen host behöver startas om 👍" if last_poll else "Ingen poll har körts än."
    lines = []
    for h, st, guest, excluded in sorted(rows, key=lambda r: r[0].friendly_name.lower()):
        if st and st.state in STATE_LABEL:
            state = STATE_LABEL[st.state]
            if st.remind_at and st.state in ("declined", "rebooted"):
                state += f" – {ts(st.remind_at)}"
        else:
            state = "🆕 Ej frågad än"
        where = "undantagen" if excluded else (guest.label if guest else "ingen VM/LXC i PDM – koppla med /link")
        lines.append(f"**{cut(h.friendly_name, 60)}** · {state}\n  {cut(where, 120)}")
    if lines:
        text = ""
        for i, line in enumerate(lines):
            if len(text) + len(line) > 3800:
                text += f"\n… och {len(lines) - i} till"
                break
            text += line + "\n"
        e.description = text
    if last_poll:
        e.set_footer(text="Enligt senaste poll")
        e.timestamp = datetime.fromtimestamp(last_poll).astimezone()
    return e
