import asyncio
import dataclasses
import logging
import time
from datetime import datetime, timedelta

import discord
import httpx
from discord import app_commands

from . import config as cfgmod
from .ai import Summarizer
from .discord_ui import (RebootButton, ask_embed, cut, ask_view, host_embed, overview_embed, patch_embed,
                         reboots_embed,
                         status_embed, ts, unmanaged_embed)
from .logic import ASK, NOTIFY_UNMANAGED, RESOLVE, decide
from .patching import (TERMINAL, PatchAuthError, PatchClient, PatchConflict, PatchRefused,
                       apt_errors, retry_due, should_patch)
from .patchmon import Host, PatchMon
from .proxmox import PDM, Guest, find_guest, reboot
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("aipatch")

CLEANUP_DELETE_DELAY = 1.1  # Seconds between single deletes, Discord allows about 5 per 5 s


# Suppress the PyNaCl warning because the bot doesn't use voice
discord.VoiceClient.warn_nacl = False


def describe_error(e: Exception) -> str:
    """Summarize the error. Include the URL since httpx timeouts have no message."""
    text = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
    if isinstance(e, httpx.RequestError):
        try:
            text += f" ({e.request.method} {e.request.url})"
        except RuntimeError:  # No request attached
            pass
    return text


class Bot(discord.Client):
    def __init__(self, cfg: cfgmod.Config):
        super().__init__(intents=discord.Intents.default())
        self.cfg = cfg
        self.store = Store(cfg.db_path)
        self.pm = PatchMon(cfg.patchmon_url, cfg.patchmon_key, cfg.patchmon_secret)
        self.ai = Summarizer(cfg.ollama_url, cfg.ollama_model)
        self.pdm = PDM(cfg.pdm_url, cfg.pdm_token_id, cfg.pdm_token_secret, cfg.pdm_verify)
        self.patcher = (PatchClient(cfg.patchmon_url, cfg.patchmon_username, cfg.patchmon_password)
                        if cfg.auto_patch else None)
        self.guests: list[Guest] = []
        self.remote_errors: list[str] = []
        self.hosts: dict[str, Host] = {}
        self._tasks: set[asyncio.Task] = set()
        self.last_poll: float | None = None
        self.last_poll_error = ""
        # Save outage state so restarts neither lose nor duplicate alerts
        since = self.store.get_meta("poll_fail_since")
        msg_id = self.store.get_meta("outage_msg_id")
        self.poll_fail_since: float | None = float(since) if since else None  # First failure in the current streak
        self.poll_fails = int(self.store.get_meta("poll_fails") or 0)
        self.outage_msg_id: int | None = int(msg_id) if msg_id else None  # Alert in the channel
        self._poll_lock = asyncio.Lock()
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    async def setup_hook(self):
        self.add_dynamic_items(RebootButton)
        await self._sync_commands()
        # If the bot restarted during a reboot, wait out the grace period and ask again if needed
        for st in self.store.all_active():
            if st.state == "pending" and st.message_id is None:
                # The bot stopped mid-send. Ask again on the first poll
                self.store.transition(st.host_id, "pending", "declined", 0)
            if st.state == "rebooting":
                self.store.transition(st.host_id, "rebooting", "rebooted",
                                      time.time() + self.cfg.post_reboot_grace_hours * 3600)
        self._spawn(self.poll_loop())

    def _spawn(self, coro):
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def guest_for(self, host: Host) -> Guest | None:
        links = self.store.links()
        if host.id in links:
            return find_guest(host, self.guests, links[host.id])
        taken = set(links.values())
        g = find_guest(host, self.guests, taken=taken)
        # A guest can have only one host. Multiple unlinked name matches are ambiguous
        if g and any(o.id != host.id and o.id not in links and find_guest(o, self.guests, taken=taken) == g
                     for o in self.hosts.values()):
            return None
        return g

    def invalidate_question(self, h: Host) -> str | None:
        """Prevent approval of pending requests for the old target when the link changes.
        Return an error message if the link cannot change right now."""
        st = self.store.get(h.id)
        if not st:
            return None
        if st.state == "rebooting":
            return f"A reboot of {h.friendly_name} is in progress – wait for it to finish."
        if st.state == "pending":
            # Atomic transition: a concurrent approval either wins (rebooting) or gets rejected
            if not self.store.transition(h.id, "pending", "declined", 0):
                return f"The request for {h.friendly_name} was just handled – try again."
            self._spawn(self.edit_message(st.message_id, "🔗 Link changed – a new request will follow",
                                          discord.Color.light_grey()))
        return None

    def excluded(self, host: Host) -> bool:
        names = {n.lower() for n in (host.hostname, host.hostname.split(".")[0], host.friendly_name) if n}
        g = self.guest_for(host)
        if g:
            names.add(g.name.lower())
        return bool(names & self.cfg.exclude_hosts)

    def target_for(self, host: Host) -> Guest | None:
        if self.excluded(host):
            return None
        return self.guest_for(host)

    async def channel(self) -> discord.abc.Messageable:
        return self.get_channel(self.cfg.discord_channel_id) or await self.fetch_channel(
            self.cfg.discord_channel_id)

    async def poll_loop(self):
        await self.wait_until_ready()
        log.info("Started. DRY_RUN=%s, AI=%s, PDM=%s, excluded=%s, AUTO_PATCH=%s", self.cfg.dry_run,
                 self.cfg.ollama_model if self.cfg.ollama_url else "off", self.cfg.pdm_url,
                 ",".join(sorted(self.cfg.exclude_hosts)) or "-", self.cfg.auto_patch)
        while not self.is_closed():
            if not await self.run_poll():
                # Wait for the manual /poll to set last_poll to avoid a busy loop
                async with self._poll_lock:
                    pass
            # Count from the last poll – a manual /poll postpones the next one
            while not self.is_closed():
                left = (self.last_poll or 0) + self.cfg.poll_interval_min * 60 - time.time()
                if left <= 0:
                    break
                await asyncio.sleep(min(left, 30))

    async def run_poll(self) -> bool:
        """Run a poll unless one is already in progress. Return False if busy."""
        if self._poll_lock.locked():
            return False
        async with self._poll_lock:
            try:
                await self.poll_once()
            except Exception as e:
                self.last_poll_error = describe_error(e)
                self.poll_fails += 1
                if self.poll_fail_since is None:
                    self.poll_fail_since = time.time()
                if isinstance(e, httpx.TransportError):
                    # One line suffices for network errors (timeout, connection refused, DNS)
                    log.warning("Poll failed (%d consecutive failures): %s", self.poll_fails, self.last_poll_error)
                else:
                    log.exception("Poll failed (%d consecutive failures)", self.poll_fails)
                self._save_outage()
                await self._safe(self.maybe_alert_outage())
            else:
                await self._safe(self.clear_outage())
            self.last_poll = time.time()
        return True

    async def maybe_alert_outage(self):
        """Alert the channel once after at least POLL_ALERT_MIN minutes of failed polls."""
        if (self.outage_msg_id is not None or self.poll_fail_since is None
                or self.cfg.poll_alert_min <= 0
                or time.time() - self.poll_fail_since < self.cfg.poll_alert_min * 60):
            return
        embed = discord.Embed(
            title="⚠️ Polling failed",
            description=(f"No successful poll since {ts(self.poll_fail_since)} "
                         f"({self.poll_fails} consecutive failures). Reboot requests and patching "
                         f"are paused until polling resumes.\n\nLast error: `{cut(self.last_poll_error, 900)}`"),
            color=discord.Color.red())
        try:
            msg = await (await self.channel()).send(embed=embed)
            self.outage_msg_id = msg.id
            self._save_outage()
            log.warning("Sent poll failure alert to the channel")
        except Exception as e:  # Discord may also be down – retry next time
            log.warning("Could not send poll failure alert: %s", e)

    async def clear_outage(self):
        if self.poll_fail_since is not None:
            log.info("Polling resumed after %d failed attempts", self.poll_fails)
        self.last_poll_error = ""
        self.poll_fail_since = None
        self.poll_fails = 0
        # Keep the alert ID until the edit succeeds so we can retry on the next poll
        if self.outage_msg_id is not None and await self._mark_recovered(self.outage_msg_id):
            self.outage_msg_id = None
        self._save_outage()

    async def _mark_recovered(self, message_id: int) -> bool:
        try:
            msg = await (await self.channel()).fetch_message(message_id)
            await msg.edit(embed=status_embed(msg.embeds[0] if msg.embeds else None,
                                              f"✅ Polling resumed ({ts(time.time())})",
                                              discord.Color.green()))
            return True
        except discord.NotFound:
            return True  # Already gone – nothing to update
        except Exception as e:
            log.warning("Could not resolve poll alert, will retry on the next poll: %s", e)
            return False

    def _save_outage(self):
        self.store.set_meta("poll_fail_since", self.poll_fail_since)
        self.store.set_meta("poll_fails", self.poll_fails or None)
        self.store.set_meta("outage_msg_id", self.outage_msg_id)

    @staticmethod
    async def _safe(coro):
        """Keep the poll loop running even if sending or resolving an alert fails."""
        try:
            await coro
        except Exception:
            log.exception("Error handling poll alert")

    async def poll_once(self):
        hosts = await self.pm.hosts()
        # Without the guest list we cannot determine what to reboot – skip this poll
        self.guests, self.remote_errors = await self.pdm.guests()
        self.hosts = {h.id: h for h in hosts}
        log.info("%d hosts in PatchMon, %d guests in PDM", len(hosts), len(self.guests))
        if self.remote_errors:
            log.warning("PDM remotes unavailable: %s – skipping reboots and notices for unmatched hosts",
                        ", ".join(self.remote_errors))
        now = time.time()
        for h in hosts:
            try:
                await self.handle_host(h, now)
            except Exception:
                log.exception("Failed to process %s", h.friendly_name)
        if self.patcher:
            await self.patch_round(hosts, now)

    # --- Slash commands ---
    def _register_commands(self):
        @self.tree.command(name="reboot",
                           description="Resend the reboot request (Approve/Decline) now – requires approval to reboot")
        @app_commands.describe(host="Host (leave blank for all hosts that need a reboot and have no pending request)")
        async def reboot_cmd(it: discord.Interaction, host: str | None = None):
            await self.on_reboot_cmd(it, host)

        @reboot_cmd.autocomplete("host")
        async def reboot_host_ac(it: discord.Interaction, current: str):
            return self.host_choices(it, current, only=lambda h: h.needs_reboot)

        @self.tree.command(name="link", description="Link a PatchMon host to a Proxmox VM/LXC")
        @app_commands.describe(host="PatchMon host", guest="Proxmox VM/LXC (via PDM)")
        async def link(it: discord.Interaction, host: str, guest: str):
            await self.on_link(it, host, guest)

        @self.tree.command(name="unlink", description="Remove a manual host → VM/LXC link")
        @app_commands.describe(host="PatchMon host")
        async def unlink(it: discord.Interaction, host: str):
            await self.on_unlink(it, host)

        @link.autocomplete("host")
        async def link_host_ac(it: discord.Interaction, current: str):
            return self.host_choices(it, current)

        @unlink.autocomplete("host")
        async def unlink_host_ac(it: discord.Interaction, current: str):
            linked = self.store.links()
            return self.host_choices(it, current, only=lambda h: h.id in linked)

        @link.autocomplete("guest")
        async def link_guest_ac(it: discord.Interaction, current: str):
            if it.channel_id != self.cfg.discord_channel_id:
                return []
            cur = current.lower()
            hits = sorted((g for g in self.guests if cur in g.label.lower()),
                          key=lambda g: (g.name.lower(), g.remote, g.vmid))
            return [app_commands.Choice(name=g.label[:100], value=f"{g.remote}:{g.vmid}"[:100])
                    for g in hits[:25]]

        @self.tree.command(name="cleanup",
                           description="Delete bot messages for hosts that no longer need a reboot")
        async def cleanup(it: discord.Interaction):
            await self.on_cleanup(it)

        @self.tree.command(name="reboots", description="Show hosts that need a reboot")
        async def reboots(it: discord.Interaction):
            await self.on_reboots(it)

        @self.tree.command(name="poll", description="Poll PatchMon and PDM now")
        async def poll(it: discord.Interaction):
            await self.on_poll(it)

        @self.tree.command(name="status", description="Show the status of aipatch or a specific host")
        @app_commands.describe(host="PatchMon hostname (optional)")
        async def status(it: discord.Interaction, host: str | None = None):
            await self.on_status(it, host)

        @status.autocomplete("host")
        async def host_autocomplete(it: discord.Interaction, current: str):
            return self.host_choices(it, current)

    def host_choices(self, it: discord.Interaction, current: str, only=None) -> list[app_commands.Choice]:
        if it.channel_id != self.cfg.discord_channel_id:
            return []  # Hide hostnames outside the private channel
        cur = current.lower()
        hits = sorted((h for h in self.hosts.values()
                       if cur in h.friendly_name.lower() and (only is None or only(h))),
                      key=lambda h: h.friendly_name.lower())
        # Use the ID as the value so truncating long names doesn't break lookups
        return [app_commands.Choice(name=h.friendly_name[:100], value=h.id[:100]) for h in hits[:25]]

    async def _sync_commands(self):
        # Sync to the bot channel's guild for immediate updates. Global sync can take time
        try:
            ch = await self.fetch_channel(self.cfg.discord_channel_id)
            guild = getattr(ch, "guild", None)
            if guild is None:
                log.warning("Bot channel is outside a server – skipping /status registration")
                return
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Registered slash commands in server %s", guild.id)
        except discord.HTTPException as e:
            log.warning("Could not register slash commands: %s", e)

    async def reask(self, h: Host, skip_open: bool = False) -> str:
        """Send a reboot request for h now regardless of reminder time. Return a user message.
        skip_open: skip hosts with pending requests (for /reboot without a host)."""
        if not h.needs_reboot:
            return f"{h.friendly_name} does not need a reboot according to PatchMon."
        if not self.target_for(h):
            return (f"{h.friendly_name}: excluded." if self.excluded(h) else
                    f"{h.friendly_name}: no VM/LXC in PDM – use /link to link one.")
        # Hold the poll lock to prevent duplicate requests
        async with self._poll_lock:
            st = self.store.get(h.id)
            if st and st.state == "rebooting":
                return f"{h.friendly_name}: reboot already in progress."
            if skip_open and st and st.state == "pending":
                return f"{h.friendly_name}: already has a pending request."
            try:
                sent = await self.ask(h, st)  # Delete or replace the previous request
            except Exception as e:
                log.exception("Could not send request for %s", h.friendly_name)
                return f"⚠️ {h.friendly_name}: could not send request: {e}"
        if not sent:
            return f"{h.friendly_name}: request just handled – no new request sent."
        return f"🔁 Reboot request sent for {h.friendly_name}."

    async def on_reboot_cmd(self, it: discord.Interaction, query: str | None):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Use /reboot in <#{self.cfg.discord_channel_id}>.",
                                           ephemeral=True)
            return
        if query:
            h = self.find_host(query)
            if not h:
                await it.response.send_message(f"No host named `{query}` found.", ephemeral=True)
                return
            todo = [h]
        else:
            # All manageable hosts without a pending request (declined, newly linked, etc.)
            todo = [h for h in self.hosts.values() if h.needs_reboot and self.target_for(h)
                    and not ((st := self.store.get(h.id)) and st.state in ("pending", "rebooting"))]
            if not todo:
                await it.response.send_message("No hosts to ask about – all have a pending request "
                                               "or lack a VM/LXC (see /reboots for details).", ephemeral=True)
                return
        await it.response.defer(ephemeral=True, thinking=True)
        log.info("%s resent reboot requests for %s", it.user.display_name,
                 ", ".join(h.friendly_name for h in todo))
        lines = [await self.reask(h, skip_open=query is None)
                 for h in sorted(todo, key=lambda h: h.friendly_name.lower())]
        out = "\n".join(lines)
        await it.followup.send(out if len(out) <= 1900 else out[:1890] + "\n…", ephemeral=True)

    async def on_link(self, it: discord.Interaction, query: str, guest_ref: str):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Use /link in <#{self.cfg.discord_channel_id}>.", ephemeral=True)
            return
        h = self.find_host(query)
        if not h:
            await it.response.send_message(f"No host named `{query}` found.", ephemeral=True)
            return
        remote, _, vmid = guest_ref.rpartition(":")
        g = next((g for g in self.guests if g.remote == remote and str(g.vmid) == vmid), None)
        if not g:
            await it.response.send_message("Guest not found in PDM. Select one from the list.", ephemeral=True)
            return
        ref = (g.remote, g.vmid)
        other = {self.hosts[hid].friendly_name if hid in self.hosts else hid
                 for hid, r in self.store.links().items() if r == ref and hid != h.id}
        # Include name matches – a guest can have only one host
        other |= {o.friendly_name for o in self.hosts.values()
                  if o.id != h.id and (g2 := self.guest_for(o)) and (g2.remote, g2.vmid) == ref}
        if other:
            await it.response.send_message(
                f"{g.label} already belongs to {', '.join(sorted(other))} (linked or matched by name). "
                "Run /unlink or rename it first.", ephemeral=True)
            return
        if err := self.invalidate_question(h):
            await it.response.send_message(err, ephemeral=True)
            return
        who = it.user.display_name
        self.store.set_link(h.id, g.remote, g.vmid, who)
        self.store.log(h.id, h.friendly_name, "linked", who, g.label)
        log.info("%s linked %s to %s", who, h.friendly_name, g.label)
        msg = f"🔗 {h.friendly_name} → {g.label}"
        if self.excluded(h):
            msg += "\n⚠️ Host/guest excluded (EXCLUDE_HOSTS/PDM) – the bot won't reboot it."
            await it.response.send_message(msg, ephemeral=True)
            return
        if not h.needs_reboot:
            await it.response.send_message(msg, ephemeral=True)
            return
        # Send the reboot request now (the AI summary can exceed Discord's 3 s limit)
        await it.response.defer(ephemeral=True, thinking=True)
        msg += "\n" + await self.reask(h)
        await it.followup.send(msg[:1900], ephemeral=True)

    async def on_unlink(self, it: discord.Interaction, query: str):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Use /unlink in <#{self.cfg.discord_channel_id}>.", ephemeral=True)
            return
        h = self.find_host(query)
        if not h or h.id not in self.store.links():
            await it.response.send_message(f"`{query}` has no manual link.", ephemeral=True)
            return
        if err := self.invalidate_question(h):
            await it.response.send_message(err, ephemeral=True)
            return
        self.store.del_link(h.id)
        who = it.user.display_name
        self.store.log(h.id, h.friendly_name, "unlinked", who)
        log.info("%s removed the link for %s", who, h.friendly_name)
        await it.response.send_message(f"Removed the link for {h.friendly_name}. Name matching is active again.",
                                       ephemeral=True)

    async def on_cleanup(self, it: discord.Interaction):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Use /cleanup in <#{self.cfg.discord_channel_id}>.",
                                           ephemeral=True)
            return
        await it.response.defer(ephemeral=True, thinking=True)
        log.info("%s started channel cleanup", it.user.display_name)
        try:
            n = await self.cleanup_channel()
            text = f"🧹 Deleted {n} messages. Only items that still need attention remain."
            log.info("Channel cleanup done, %d messages deleted", n)
        except discord.HTTPException as e:
            text = f"⚠️ Cleanup failed: {e}"[:1900]
            log.warning("Channel cleanup failed: %s", e)
        try:
            await it.followup.send(text, ephemeral=True)
        except discord.HTTPException as e:
            # The interaction token expires after 15 minutes; a long cleanup of old messages can outlast it
            log.info("Could not report cleanup result to %s: %s", it.user.display_name, e)

    async def on_reboots(self, it: discord.Interaction):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Use /reboots in <#{self.cfg.discord_channel_id}>.",
                                           ephemeral=True)
            return
        rows = [(h, self.store.get(h.id), self.guest_for(h), self.excluded(h))
                for h in self.hosts.values() if h.needs_reboot]
        await it.response.send_message(embed=reboots_embed(rows, self.last_poll), ephemeral=True)

    async def on_poll(self, it: discord.Interaction):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Use /poll in <#{self.cfg.discord_channel_id}>.",
                                           ephemeral=True)
            return
        if self._poll_lock.locked():
            await it.response.send_message("A poll is already in progress – check /status shortly.", ephemeral=True)
            return
        # Defer the response because AI summaries can push a poll past Discord's 3 s limit
        await it.response.defer(ephemeral=True, thinking=True)
        log.info("%s started a manual poll", it.user.display_name)
        if not await self.run_poll():
            await it.followup.send("A poll is already in progress – check /status shortly.", ephemeral=True)
            return
        if self.last_poll_error:
            msg = f"⚠️ Poll failed: {self.last_poll_error}"
        else:
            hosts = list(self.hosts.values())
            msg = (f"✅ Done: {len(hosts)} hosts, {sum(h.needs_reboot for h in hosts)} need a reboot, "
                   f"{len(self.guests)} guests in PDM.")
            if self.remote_errors:
                msg += f" ⚠️ Unavailable: {', '.join(self.remote_errors)}."
        await it.followup.send(msg[:1900], ephemeral=True)

    def find_host(self, query: str) -> Host | None:
        q = query.strip().lower()
        for h in self.hosts.values():
            names = {h.friendly_name.lower(), h.hostname.lower(), h.hostname.split(".")[0].lower(), h.id}
            if q in names:
                return h
        return None

    async def on_status(self, it: discord.Interaction, query: str | None):
        # Only the bot channel is guaranteed to be private
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Use /status in <#{self.cfg.discord_channel_id}>.",
                                           ephemeral=True)
            return
        if query:
            h = self.find_host(query)
            if not h:
                await it.response.send_message(f"No host named `{query}` found in the last poll.",
                                               ephemeral=True)
                return
            embed = host_embed(h, self.store.get(h.id), self.store.get_patch(h.id),
                               self.guest_for(h), self.excluded(h), self.store.events(h.id),
                               linked=h.id in self.store.links())
        else:
            embed = overview_embed(
                hosts=list(self.hosts.values()), guests=len(self.guests), remote_errors=self.remote_errors,
                states=self.store.all_active(), patches=self.store.active_patches(),
                last_poll=self.last_poll, last_error=self.last_poll_error,
                next_poll=self.last_poll + self.cfg.poll_interval_min * 60 if self.last_poll else None,
                dry_run=self.cfg.dry_run, auto_patch=self.cfg.auto_patch)
        await it.response.send_message(embed=embed, ephemeral=True)

    # --- Automatic patching via PatchMon ---
    def patch_excluded(self, h: Host) -> bool:
        names = {n.lower() for n in (h.hostname, h.hostname.split(".")[0], h.friendly_name) if n}
        return bool(names & self.cfg.auto_patch_exclude)

    async def patch_round(self, hosts: list[Host], now: float):
        try:
            await self.check_patch_runs()
        except PatchAuthError as e:
            log.error("Auto-patch: %s", e)
            return
        except Exception:
            log.exception("Could not read patch run status")
        for h in hosts:
            st = self.store.get(h.id)
            if st and st.state == "rebooting":
                continue  # Skip patching during a reboot
            if not should_patch(h, self.store.get_patch(h.id), now, self.cfg.auto_patch_cooldown_hours,
                                self.patch_excluded(h), self.cfg.auto_patch_retry_min,
                                self.cfg.auto_patch_retries):
                continue
            try:
                await self.start_patch(h)
            except PatchAuthError as e:
                log.error("Auto-patch: %s", e)
                return  # Same error for all hosts
            except PatchConflict:
                log.info("%s already has an active patch run in PatchMon", h.friendly_name)
            except PatchRefused as e:
                # Wait for the cooldown to avoid repeating the same error on every poll
                log.warning("PatchMon refused to patch %s: %s", h.friendly_name, e)
                self.store.set_patch(h.id, h.friendly_name, None, "refused")
                self.store.log(h.id, h.friendly_name, "patch_refused", detail=str(e))
                try:
                    msg = await (await self.channel()).send(embed=status_embed(
                        patch_embed(h, ""), f"⚠️ PatchMon refused the request: {e}. Retrying in "
                        f"{self.cfg.auto_patch_cooldown_hours:g} h.", discord.Color.red()))
                    self.store.set_patch(h.id, h.friendly_name, None, "refused", msg.id)
                except discord.HTTPException as de:
                    log.warning("Could not post to Discord: %s", de)
            except Exception:
                log.exception("Could not start patching %s", h.friendly_name)

    async def start_patch(self, h: Host):
        prev = self.store.get_patch(h.id)
        attempt = prev.attempts + 1 if prev and retry_due(prev, self.cfg.auto_patch_retries) else 1
        if self.cfg.dry_run:
            log.info("[DRY_RUN] Would patch %s (%d updates)", h.friendly_name, h.updates_count)
            msg = await (await self.channel()).send(embed=patch_embed(h, "", dry_run=True))
            # Apply the cooldown to avoid dry-run messages on every poll
            self.store.set_patch(h.id, h.friendly_name, None, "completed", msg.id)
            return
        d = await self.patcher.trigger(h.id, self.cfg.auto_patch_immediate)
        run_id = d["patch_run_id"]
        self.store.set_patch(h.id, h.friendly_name, run_id, "queued", attempts=attempt)
        self.store.log(h.id, h.friendly_name, "patch_triggered",
                       detail=run_id + (f" (attempt {attempt})" if attempt > 1 else ""))
        run_at = d.get("run_at") or ""
        try:
            run_at = ts(datetime.fromisoformat(run_at.replace("Z", "+00:00")).timestamp())
        except ValueError:
            pass
        log.info("Started patching %s (run %s, scheduled for %s)", h.friendly_name, run_id, d.get("run_at"))
        msg = await (await self.channel()).send(embed=patch_embed(h, run_at, attempt=attempt))
        self.store.set_patch(h.id, h.friendly_name, run_id, "queued", msg.id, attempts=attempt)

    async def check_patch_runs(self):
        for ps in self.store.active_patches():
            if not ps.run_id:
                continue
            try:
                run = await self.patcher.run(ps.run_id)
            except PatchAuthError:
                raise
            except Exception as e:
                if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:
                    run = {"status": "cancelled", "error_message": "patch run no longer exists in PatchMon"}
                else:
                    log.warning("Could not read patch run %s for %s: %s", ps.run_id, ps.name, e)
                    continue
            status = run.get("status") or ps.status
            if status == ps.status:
                continue
            failed_at = time.time() if status == "failed" else None
            self.store.set_patch_status(ps.host_id, status, failed_at)
            if status not in TERMINAL:
                continue
            err = cut(run.get("error_message") or status, 200)
            apt = apt_errors(run.get("shell_output")) if status != "completed" else ""
            self.store.log(ps.host_id, ps.name, f"patch_{status}",
                           detail=(run.get("error_message") or "") + (f"\n{apt}" if apt else ""))
            if status == "completed":
                extra = " – reboot required, request to follow" if run.get("reboot_required") else ""
                await self.edit_message(ps.message_id, f"✅ Patched{extra}", discord.Color.green())
                log.info("Finished patching %s", ps.name)
            else:
                text = f"⚠️ Patching {status}: {err}"
                if apt:
                    text += f"\n```\n{apt}\n```"
                if status == "failed":
                    if retry_due(dataclasses.replace(ps, status=status), self.cfg.auto_patch_retries):
                        when = failed_at + self.cfg.auto_patch_retry_min * 60
                        text += f"\n🔁 Retrying {ts(when)} (if updates remain)"
                    else:
                        when = failed_at + self.cfg.auto_patch_cooldown_hours * 3600
                        text += f"\nNext attempt {ts(when)}"
                await self.edit_message(ps.message_id, text, discord.Color.red())
                log.warning("Patching %s: %s %s | %s", ps.name, status, err, apt.replace("\n", " | "))

    async def handle_host(self, h: Host, now: float):
        st = self.store.get(h.id)
        action = decide(h.needs_reboot, st, self.target_for(h) is not None, now)
        if action == ASK:
            await self.ask(h, st)
        elif action == NOTIFY_UNMANAGED:
            if self.remote_errors:
                return  # The guest may be on an unavailable remote
            msg = await (await self.channel()).send(embed=unmanaged_embed(h, self.excluded(h)))
            self.store.upsert(h.id, h.friendly_name, "unmanaged", msg.id)
            self.store.log(h.id, h.friendly_name, "unmanaged")
            if st and self.cfg.cleanup_messages:
                await self.delete_message(st.message_id)  # Replaced by the new message
        elif action == RESOLVE:
            # Transition conditionally first to avoid overwriting a concurrent approval
            if self.store.transition(h.id, st.state, "resolved"):
                self.store.log(h.id, h.friendly_name, "resolved")
                if self.cfg.cleanup_messages:
                    await self.delete_message(st.message_id)  # Resolved – keep only outstanding items in the channel
                else:
                    await self.edit_message(st.message_id, "✅ Reboot no longer required",
                                            discord.Color.green())

    async def ask(self, h: Host, prev):
        reminder = prev is not None and prev.state in ("declined", "rebooted")
        try:
            system = await self.pm.system(h.id)
        except Exception as e:
            log.warning("Could not fetch system info for %s: %s", h.friendly_name, e)
            system = {}
        summary = await self.ai.summarize(h, system)
        # Record before sending (message_id=None until sent). Skip sending if the state changed
        # while waiting for the AI (e.g. someone approved the previous request).
        if not self.store.claim_pending(h.id, h.friendly_name, prev):
            log.info("State of %s changed during preparation – skipping new request", h.friendly_name)
            return False
        old_id = prev.message_id if prev else None
        try:
            msg = await (await self.channel()).send(embed=ask_embed(h, summary, reminder,
                                                                      self.target_for(h)),
                                                    view=ask_view(h.id))
            self.store.set_message(h.id, msg.id)
        except Exception:
            self.store.release_pending(h.id, prev)
            raise
        self.store.log(h.id, h.friendly_name, "asked", detail="reminder" if reminder else "")
        if old_id:
            if self.cfg.cleanup_messages:
                await self.delete_message(old_id)  # New message replaces the old request or status
            elif prev.state == "pending":
                await self.edit_message(old_id, "Replaced by a new request", discord.Color.light_grey())
        log.info("Requested reboot of %s", h.friendly_name)
        return True

    async def delete_message(self, message_id: int | None):
        if not message_id:
            return
        try:
            await (await self.channel()).get_partial_message(message_id).delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            log.warning("Could not delete message %s: %s", message_id, e)

    def keep_message_ids(self) -> set[int]:
        """Keep pending reboot cases and the latest patch message for each host."""
        ids = {s.message_id for s in self.store.all_active()}
        ids |= {p.message_id for p in self.store.all_patches()}
        ids.add(self.outage_msg_id)
        return {i for i in ids if i}

    async def cleanup_channel(self) -> int:
        """Delete the bot's outdated messages.

        Select candidates under the poll lock to avoid marking a request as stale before
        its message_id is saved. Stale messages stay stale, so delete them outside the lock
        to avoid blocking polls when Discord rate limits apply.
        """
        async with self._poll_lock:
            keep = self.keep_message_ids()
            ch = await self.channel()
            stale = [m async for m in ch.history(limit=None)
                     if m.author.id == self.user.id and m.id not in keep]
        keep = self.keep_message_ids()  # Extra safeguard: re-read after releasing the lock
        stale = [m for m in stale if m.id not in keep]
        # Bulk delete takes up to 100 messages per request but only accepts messages younger
        # than 14 days. Older messages must be deleted one by one, which Discord limits to
        # about 5 per 5 seconds per channel, so pace those instead of hitting 429 responses.
        cutoff = discord.utils.utcnow() - timedelta(days=13, hours=23)
        recent = [m for m in stale if m.created_at > cutoff]
        old = [m for m in stale if m.created_at <= cutoff]
        log.info("Cleanup: %d stale messages, %d recent (bulk) and %d older than 14 days (one by one)",
                 len(stale), len(recent), len(old))
        deleted = 0
        for i in range(0, len(recent), 100):
            chunk = recent[i:i + 100]
            try:
                await ch.delete_messages(chunk)
                deleted += len(chunk)
            except discord.HTTPException as e:
                # E.g. a message already gone or just past the age limit – fall back to single deletes
                log.info("Bulk delete failed (%s), deleting %d messages one by one", e, len(chunk))
                old.extend(chunk)
        for n, m in enumerate(old, 1):
            try:
                await m.delete()
                deleted += 1
            except discord.NotFound:
                pass
            if n % 25 == 0:
                log.info("Cleanup: %d/%d older messages deleted", n, len(old))
            await asyncio.sleep(CLEANUP_DELETE_DELAY)
        return deleted

    async def edit_message(self, message_id: int | None, text: str, color: discord.Color):
        if not message_id:
            return
        try:
            ch = await self.channel()
            msg = await ch.fetch_message(message_id)
            await msg.edit(embed=status_embed(msg.embeds[0] if msg.embeds else None, text, color),
                           view=None)
        except discord.HTTPException as e:
            log.warning("Could not edit message %s: %s", message_id, e)

    async def on_reboot_button(self, it: discord.Interaction, action: str, host_id: str):
        st = self.store.get(host_id)
        # Accept only the stored request, ignoring older ones still in the channel
        if not st or st.message_id is None or st.message_id != it.message.id:
            await it.response.send_message("This request is no longer active.", ephemeral=True)
            return
        who = it.user.display_name
        old = it.message.embeds[0] if it.message.embeds else None

        if action == "decline":
            remind_at = time.time() + self.cfg.remind_hours * 3600
            if not self.store.transition(host_id, "pending", "declined", remind_at):
                await it.response.send_message("Already handled.", ephemeral=True)
                return
            self.store.log(host_id, st.name, "declined", who)
            await it.response.edit_message(
                embed=status_embed(old, f"❌ Declined by {who}. Reminder {ts(remind_at)}",
                                   discord.Color.red()), view=None)
            log.info("%s declined the reboot of %s", who, st.name)
            return

        host = self.hosts.get(host_id)
        target = self.target_for(host) if host else None
        if not target:
            await it.response.send_message("No unique VM/LXC match for that name in Proxmox.", ephemeral=True)
            return
        # Missing remotes can make name matches ambiguous. Manual links (remote+vmid) stay unique
        if self.remote_errors and host_id not in self.store.links():
            await it.response.send_message(
                f"PDM remotes unavailable ({', '.join(self.remote_errors)}) – cannot verify "
                "the guest match. Try again later.", ephemeral=True)
            return
        if not self.store.transition(host_id, "pending", "rebooting"):
            await it.response.send_message("Already handled.", ephemeral=True)
            return
        self.store.log(host_id, st.name, "approved", who)
        log.info("%s approved the reboot of %s", who, st.name)
        # Start the job even if the Discord edit fails
        self._spawn(self.do_reboot(host_id, st.name, it.message.id, target, who))
        try:
            await it.response.edit_message(
                embed=status_embed(old, f"🔄 Approved by {who} – rebooting...", discord.Color.blurple()),
                view=None)
        except discord.HTTPException as e:
            log.warning("Could not update message: %s", e)

    async def do_reboot(self, host_id, name, message_id, target, who):
        try:
            host = self.hosts.get(host_id)
            result = await reboot(self.pdm, target, host.ip if host else "",
                                  self.cfg.reboot_timeout_min, self.cfg.dry_run)
        except Exception as e:
            log.error("Reboot of %s failed: %s", name, e)
            self.store.log(host_id, name, "reboot_failed", who, str(e))
            self.store.transition(host_id, "rebooting", "declined", time.time())  # Ask again on the next poll
            await self.edit_message(message_id, f"⚠️ Reboot failed: {e}", discord.Color.red())
            return
        grace = time.time() + self.cfg.post_reboot_grace_hours * 3600
        self.store.transition(host_id, "rebooting", "rebooted", grace)
        self.store.log(host_id, name, "rebooted", who, result)
        await self.edit_message(message_id, f"✅ {result} (approved by {who})", discord.Color.green())
        log.info("%s: %s", name, result)


def main():
    cfg = cfgmod.load()
    Bot(cfg).run(cfg.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
