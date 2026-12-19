import logging
import re
from datetime import datetime

import discord

from .patchmon import Host

log = logging.getLogger(__name__)


def cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def ask_embed(host: Host, summary: str, reminder: bool = False, guest=None) -> discord.Embed:
    title = ("⏰ Reminder: " if reminder else "🔁 ") + f"{host.friendly_name} needs a reboot"
    e = discord.Embed(title=cut(title, 256), description=cut(summary, 1500), color=discord.Color.orange())
    e.add_field(name="Host", value=cut(f"{host.hostname} ({host.ip})", 200), inline=True)
    e.add_field(name="OS", value=cut(host.os or "?", 200), inline=True)
    e.add_field(name="Updates", value=f"{host.updates_count} ({host.security_updates_count} security)",
                inline=True)
    if guest:
        e.add_field(name="Proxmox reboot target", value=cut(guest.label, 200), inline=False)
    e.set_footer(text=f"PatchMon ID {host.id}")
    return e


def patch_embed(host: Host, run_at: str, dry_run: bool = False, attempt: int = 1) -> discord.Embed:
    title = ("🧪 [DRY_RUN] Would patch " if dry_run else "🩹 Patching ") + host.friendly_name
    if attempt > 1:
        title += f" (attempt {attempt})"
    e = discord.Embed(title=cut(title, 256), color=discord.Color.blue())
    e.add_field(name="Updates", value=f"{host.updates_count} ({host.security_updates_count} security)",
                inline=True)
    e.add_field(name="OS", value=cut(host.os or "?", 200), inline=True)
    if run_at:
        e.add_field(name="Scheduled time (PatchMon policy)", value=run_at, inline=False)
    e.set_footer(text=f"PatchMon ID {host.id}")
    return e


def status_embed(old: discord.Embed | None, text: str, color: discord.Color) -> discord.Embed:
    e = old.copy() if old else discord.Embed()
    e.color = color
    e.add_field(name="Status", value=cut(text, 1000), inline=False)
    return e


def unmanaged_embed(host: Host, excluded: bool = False) -> discord.Embed:
    why = ("This host is excluded (EXCLUDE_HOSTS or PDM itself) – the bot can't start it again "
           "after shutdown. Reboot it manually." if excluded else
           "The bot can't reboot this host because it couldn't identify a unique Proxmox VM/LXC by name. "
           "Use `/link`, rename the guest to match PatchMon, or reboot it manually.")
    return discord.Embed(
        title=cut(f"ℹ️ {host.friendly_name} needs a reboot", 256),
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
            log.exception("Button %s failed for %s", self.action, self.host_id)
            msg = f"⚠️ Something went wrong: {type(e).__name__}: {e}"[:1900]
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
    "pending": "⏳ Awaiting response",
    "declined": "❌ Declined",
    "rebooting": "🔄 Rebooting",
    "rebooted": "✅ Rebooted, waiting for PatchMon",
    "unmanaged": "ℹ️ Bot can't reboot this host",
}


def _names(items: list[str], n: int = 15) -> str:
    s = ", ".join(items[:n]) + (f" … (+{len(items) - n})" if len(items) > n else "")
    return cut(s or "–", 700)  # 6 lists × 700 plus other fields < 6000 (Discord's limit per embed)


def overview_embed(*, hosts: list[Host], guests: int, remote_errors: list[str], states: list,
                   patches: list, last_poll: float | None, last_error: str, next_poll: float | None,
                   dry_run: bool, auto_patch: bool) -> discord.Embed:
    """states: unresolved HostState entries, patches: active PatchState entries."""
    ok = not last_error and not remote_errors and last_poll
    e = discord.Embed(title="📊 aipatch status",
                      color=discord.Color.green() if ok else discord.Color.orange())
    poll = ts(last_poll) if last_poll else "never (starting up)"
    if next_poll:
        poll += f", next <t:{int(next_poll)}:R>"
    flags = f"DRY_RUN={'on' if dry_run else 'off'} · AUTO_PATCH={'on' if auto_patch else 'off'}"
    e.description = f"Last poll: {poll}\n{flags}"
    if last_error:
        e.add_field(name="⚠️ Last poll failed", value=cut(last_error, 400), inline=False)
    reboot = [h for h in hosts if h.needs_reboot]
    upd = [h for h in hosts if h.updates_count]
    sec = sum(h.security_updates_count for h in hosts)
    e.add_field(name="PatchMon", value=f"{len(hosts)} hosts\nReboots needed: {len(reboot)}\n"
                f"Hosts with updates: {len(upd)} ({sec} security)", inline=True)
    pdm = f"{guests} guests"
    if remote_errors:
        pdm += f"\n⚠️ Unresponsive: {', '.join(remote_errors)}"
    e.add_field(name="PDM", value=cut(pdm, 300), inline=True)
    for state, label in STATE_LABEL.items():
        rows = [s for s in states if s.state == state]
        if not rows:
            continue
        names = [s.name + (f" (reminder {ts(s.remind_at)})" if state == "declined" and s.remind_at else "")
                 for s in rows]
        e.add_field(name=f"{label} ({len(rows)})", value=_names(names), inline=False)
    if patches:
        e.add_field(name=f"🩹 Patching in progress ({len(patches)})",
                    value=_names([f"{p.name} ({p.status})" for p in patches]), inline=False)
    if not any(s.state in STATE_LABEL for s in states) and not patches and not last_error:
        e.add_field(name="Status", value="Nothing to do right now 👍", inline=False)
    e.set_footer(text="/status host:<name> for details")
    return e


def host_embed(host: Host, state, patch, guest, excluded: bool, events: list,
               linked: bool = False) -> discord.Embed:
    e = discord.Embed(title=cut(f"🖥️ {host.friendly_name}", 256), color=discord.Color.blurple())
    e.add_field(name="Host", value=cut(f"{host.hostname} ({host.ip or '?'})", 200), inline=True)
    e.add_field(name="OS", value=cut(host.os or "?", 200), inline=True)
    e.add_field(name="Updates", value=f"{host.updates_count} ({host.security_updates_count} security)",
                inline=True)
    e.add_field(name="Needs reboot", value="Yes" if host.needs_reboot else "No", inline=True)
    if excluded:
        g = "Excluded (EXCLUDE_HOSTS / PDM)"
    else:
        g = guest.label if guest else "No unique VM/LXC match in PDM – use /link"
        if linked:
            g = (guest.label if guest else "Linked guest not found in PDM") + " (manual link)"
    e.add_field(name="Proxmox", value=cut(g, 200), inline=True)
    if state and state.state != "resolved":
        s = STATE_LABEL.get(state.state, state.state)
        if state.remind_at and state.state in ("declined", "rebooted"):
            s += f" – {ts(state.remind_at)}"
        e.add_field(name="Reboot", value=s, inline=False)
    if patch:
        e.add_field(name="Last patch run", value=f"{patch.status} {ts(patch.triggered_at)}", inline=False)
    if events:
        lines = [f"{ts(r['ts'])} {r['action']}" + (f" ({r['actor']})" if r["actor"] else "")
                 + (f": {cut(r['detail'], 80)}" if r["detail"] else "") for r in events]
        e.add_field(name="History", value=cut("\n".join(lines), 1000), inline=False)
    e.set_footer(text=f"PatchMon ID {host.id}")
    return e


def reboots_embed(rows: list, last_poll: float | None) -> discord.Embed:
    """rows: (Host, HostState|None, Guest|None, excluded) for hosts with needs_reboot."""
    e = discord.Embed(title=f"🔁 Needs reboot ({len(rows)})",
                      color=discord.Color.orange() if rows else discord.Color.green())
    if not rows:
        e.description = "No hosts need a reboot 👍" if last_poll else "No polls yet."
    lines = []
    for h, st, guest, excluded in sorted(rows, key=lambda r: r[0].friendly_name.lower()):
        if st and st.state in STATE_LABEL:
            state = STATE_LABEL[st.state]
            if st.remind_at and st.state in ("declined", "rebooted"):
                state += f" – {ts(st.remind_at)}"
        else:
            state = "🆕 No request yet"
        where = "excluded" if excluded else (guest.label if guest else "no VM/LXC in PDM – use /link")
        lines.append(f"**{cut(h.friendly_name, 60)}** · {state}\n  {cut(where, 120)}")
    if lines:
        text = ""
        for i, line in enumerate(lines):
            if len(text) + len(line) > 3800:
                text += f"\n… and {len(lines) - i} more"
                break
            text += line + "\n"
        e.description = text
    if last_poll:
        e.set_footer(text="Based on the last poll")
        e.timestamp = datetime.fromtimestamp(last_poll).astimezone()
    return e
