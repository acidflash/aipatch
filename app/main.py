import asyncio
import dataclasses
import logging
import time
from datetime import datetime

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


# Boten använder inte röst – tysta varningen om PyNaCl
discord.VoiceClient.warn_nacl = False


def describe_error(e: Exception) -> str:
    """Kort felbeskrivning. httpx-timeouts har tomt meddelande – lägg till URL:en."""
    text = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
    if isinstance(e, httpx.RequestError):
        try:
            text += f" ({e.request.method} {e.request.url})"
        except RuntimeError:  # request saknas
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
        # avbrottsläget sparas i databasen så en omstart inte tappar varningen eller skapar en dubblett
        since = self.store.get_meta("poll_fail_since")
        msg_id = self.store.get_meta("outage_msg_id")
        self.poll_fail_since: float | None = float(since) if since else None  # första fel i en obruten serie
        self.poll_fails = int(self.store.get_meta("poll_fails") or 0)
        self.outage_msg_id: int | None = int(msg_id) if msg_id else None  # varningen i kanalen
        self._poll_lock = asyncio.Lock()
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    async def setup_hook(self):
        self.add_dynamic_items(RebootButton)
        await self._sync_commands()
        # Omstart som avbröts av att boten själv startades om: vänta grace och fråga igen vid behov
        for st in self.store.all_active():
            if st.state == "pending" and st.message_id is None:
                # boten dog mitt i en sändning – fråga igen vid första poll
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
        # en gäst får bara ha en host: namnmatchar fler okopplade hosts samma gäst är ingen av dem säker
        if g and any(o.id != host.id and o.id not in links and find_guest(o, self.guests, taken=taken) == g
                     for o in self.hosts.values()):
            return None
        return g

    def invalidate_question(self, h: Host) -> str | None:
        """Kopplingen ändras: en väntande fråga gällde gamla målet och får inte kunna godkännas.
        Returnerar felmeddelande om ändringen inte får göras just nu."""
        st = self.store.get(h.id)
        if not st:
            return None
        if st.state == "rebooting":
            return f"Omstart av {h.friendly_name} pågår – vänta tills den är klar."
        if st.state == "pending":
            # atomiskt: ett samtidigt Approve vinner antingen (rebooting) eller avvisas ("Redan hanterad")
            if not self.store.transition(h.id, "pending", "declined", 0):
                return f"Frågan för {h.friendly_name} hanterades precis – försök igen."
            self._spawn(self.edit_message(st.message_id, "🔗 Kopplingen ändrades – ny fråga kommer",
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
        log.info("Startad. DRY_RUN=%s, AI=%s, PDM=%s, undantagna=%s, AUTO_PATCH=%s", self.cfg.dry_run,
                 self.cfg.ollama_model if self.cfg.ollama_url else "av", self.cfg.pdm_url,
                 ",".join(sorted(self.cfg.exclude_hosts)) or "-", self.cfg.auto_patch)
        while not self.is_closed():
            if not await self.run_poll():
                # manuell /poll pågår: vänta tills den är klar (den sätter last_poll), annars busy-loop
                async with self._poll_lock:
                    pass
            # vänta intervallet räknat från senaste poll – en manuell /poll skjuter upp nästa
            while not self.is_closed():
                left = (self.last_poll or 0) + self.cfg.poll_interval_min * 60 - time.time()
                if left <= 0:
                    break
                await asyncio.sleep(min(left, 30))

    async def run_poll(self) -> bool:
        """Kör en poll om ingen redan pågår. False = en annan poll körde redan."""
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
                    # nätverksfel (timeout, nekad anslutning, DNS) – en rad räcker, ingen traceback
                    log.warning("Poll misslyckades (%d i rad): %s", self.poll_fails, self.last_poll_error)
                else:
                    log.exception("Poll misslyckades (%d i rad)", self.poll_fails)
                self._save_outage()
                await self._safe(self.maybe_alert_outage())
            else:
                await self._safe(self.clear_outage())
            self.last_poll = time.time()
        return True

    async def maybe_alert_outage(self):
        """Varna i kanalen en gång när poll misslyckats i minst POLL_ALERT_MIN minuter."""
        if (self.outage_msg_id is not None or self.poll_fail_since is None
                or self.cfg.poll_alert_min <= 0
                or time.time() - self.poll_fail_since < self.cfg.poll_alert_min * 60):
            return
        embed = discord.Embed(
            title="⚠️ Poll misslyckas",
            description=(f"Ingen lyckad poll sedan {ts(self.poll_fail_since)} "
                         f"({self.poll_fails} försök i rad). Inga omstartsfrågor eller patchningar "
                         f"görs förrän det fungerar igen.\n\nSenaste fel: `{cut(self.last_poll_error, 900)}`"),
            color=discord.Color.red())
        try:
            msg = await (await self.channel()).send(embed=embed)
            self.outage_msg_id = msg.id
            self._save_outage()
            log.warning("Skickade varning om misslyckad poll till kanalen")
        except Exception as e:  # Discord kan också vara nere – försök igen nästa varv
            log.warning("Kunde inte skicka varning om misslyckad poll: %s", e)

    async def clear_outage(self):
        if self.poll_fail_since is not None:
            log.info("Poll fungerar igen efter %d misslyckade försök", self.poll_fails)
        self.last_poll_error = ""
        self.poll_fail_since = None
        self.poll_fails = 0
        # varnings-id:t behålls tills redigeringen lyckats, så den försöks igen nästa varv
        if self.outage_msg_id is not None and await self._mark_recovered(self.outage_msg_id):
            self.outage_msg_id = None
        self._save_outage()

    async def _mark_recovered(self, message_id: int) -> bool:
        try:
            msg = await (await self.channel()).fetch_message(message_id)
            await msg.edit(embed=status_embed(msg.embeds[0] if msg.embeds else None,
                                              f"✅ Poll fungerar igen ({ts(time.time())})",
                                              discord.Color.green()))
            return True
        except discord.NotFound:
            return True  # redan borta – inget att uppdatera
        except Exception as e:
            log.warning("Kunde inte markera pollvarningen som löst, försöker igen nästa varv: %s", e)
            return False

    def _save_outage(self):
        self.store.set_meta("poll_fail_since", self.poll_fail_since)
        self.store.set_meta("poll_fails", self.poll_fails or None)
        self.store.set_meta("outage_msg_id", self.outage_msg_id)

    @staticmethod
    async def _safe(coro):
        """Varning/återställning får aldrig stoppa poll-loopen."""
        try:
            await coro
        except Exception:
            log.exception("Fel vid hantering av pollvarning")

    async def poll_once(self):
        hosts = await self.pm.hosts()
        # utan gästlista vet vi inte vad som går att starta om – hoppa över hela varvet
        self.guests, self.remote_errors = await self.pdm.guests()
        self.hosts = {h.id: h for h in hosts}
        log.info("%d hosts i PatchMon, %d gäster i PDM", len(hosts), len(self.guests))
        if self.remote_errors:
            log.warning("PDM-remotes svarar inte: %s – inga omstarter/info för omatchade hosts",
                        ", ".join(self.remote_errors))
        now = time.time()
        for h in hosts:
            try:
                await self.handle_host(h, now)
            except Exception:
                log.exception("Hantering av %s misslyckades", h.friendly_name)
        if self.patcher:
            await self.patch_round(hosts, now)

    # --- slash-kommandon ---
    def _register_commands(self):
        @self.tree.command(name="reboot",
                           description="Skicka omstartsfrågan (Approve/Decline) igen nu – startar inte om själv")
        @app_commands.describe(host="Hosten (tomt = alla som behöver omstart och saknar öppen fråga)")
        async def reboot_cmd(it: discord.Interaction, host: str | None = None):
            await self.on_reboot_cmd(it, host)

        @reboot_cmd.autocomplete("host")
        async def reboot_host_ac(it: discord.Interaction, current: str):
            return self.host_choices(it, current, only=lambda h: h.needs_reboot)

        @self.tree.command(name="link", description="Koppla en PatchMon-host till en VM/LXC i Proxmox")
        @app_commands.describe(host="Hosten i PatchMon", guest="VM/LXC i Proxmox (via PDM)")
        async def link(it: discord.Interaction, host: str, guest: str):
            await self.on_link(it, host, guest)

        @self.tree.command(name="unlink", description="Ta bort manuell koppling host → VM/LXC")
        @app_commands.describe(host="Hosten i PatchMon")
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
                           description="Radera botens meddelanden om hosts som inte längre behöver omstart")
        async def cleanup(it: discord.Interaction):
            await self.on_cleanup(it)

        @self.tree.command(name="reboots", description="Visa hosts som behöver startas om")
        async def reboots(it: discord.Interaction):
            await self.on_reboots(it)

        @self.tree.command(name="poll", description="Läs PatchMon och PDM direkt i stället för att vänta")
        async def poll(it: discord.Interaction):
            await self.on_poll(it)

        @self.tree.command(name="status", description="Visa status för aipatch, eller för en host")
        @app_commands.describe(host="Hostnamn i PatchMon (valfritt)")
        async def status(it: discord.Interaction, host: str | None = None):
            await self.on_status(it, host)

        @status.autocomplete("host")
        async def host_autocomplete(it: discord.Interaction, current: str):
            return self.host_choices(it, current)

    def host_choices(self, it: discord.Interaction, current: str, only=None) -> list[app_commands.Choice]:
        if it.channel_id != self.cfg.discord_channel_id:
            return []  # visa inte hostnamn utanför den privata kanalen
        cur = current.lower()
        hits = sorted((h for h in self.hosts.values()
                       if cur in h.friendly_name.lower() and (only is None or only(h))),
                      key=lambda h: h.friendly_name.lower())
        # value = id så långa namn inte kapas till något som inte går att slå upp
        return [app_commands.Choice(name=h.friendly_name[:100], value=h.id[:100]) for h in hits[:25]]

    async def _sync_commands(self):
        # guild-sync syns direkt (global sync kan dröja); guilden = den där bot-kanalen ligger
        try:
            ch = await self.fetch_channel(self.cfg.discord_channel_id)
            guild = getattr(ch, "guild", None)
            if guild is None:
                log.warning("Bot-kanalen ligger inte i en server – /status registreras inte")
                return
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Slash-kommandon registrerade i server %s", guild.id)
        except discord.HTTPException as e:
            log.warning("Kunde inte registrera slash-kommandon: %s", e)

    async def reask(self, h: Host, skip_open: bool = False) -> str:
        """Skicka en ny omstartsfråga för h nu, oavsett påminnelsetid. Returnerar text till användaren.
        skip_open: rör inte hosts som redan har en öppen fråga (för /reboot utan host)."""
        if not h.needs_reboot:
            return f"{h.friendly_name} behöver inte startas om enligt PatchMon."
        if not self.target_for(h):
            return (f"{h.friendly_name}: undantagen." if self.excluded(h) else
                    f"{h.friendly_name}: ingen VM/LXC i PDM – koppla med /link.")
        # under poll-låset så pollen inte samtidigt skickar samma fråga
        async with self._poll_lock:
            st = self.store.get(h.id)
            if st and st.state == "rebooting":
                return f"{h.friendly_name}: omstart pågår redan."
            if skip_open and st and st.state == "pending":
                return f"{h.friendly_name}: har redan en öppen fråga."
            try:
                sent = await self.ask(h, st)  # raderar/ersätter tidigare fråga
            except Exception as e:
                log.exception("Kunde inte skicka fråga för %s", h.friendly_name)
                return f"⚠️ {h.friendly_name}: kunde inte skicka frågan: {e}"
        if not sent:
            return f"{h.friendly_name}: frågan hanterades just – ingen ny skickad."
        return f"🔁 Fråga om omstart skickad för {h.friendly_name}."

    async def on_reboot_cmd(self, it: discord.Interaction, query: str | None):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Använd /reboot i <#{self.cfg.discord_channel_id}>.",
                                           ephemeral=True)
            return
        if query:
            h = self.find_host(query)
            if not h:
                await it.response.send_message(f"Hittar ingen host som heter `{query}`.", ephemeral=True)
                return
            todo = [h]
        else:
            # alla hanterbara som saknar öppen fråga (nekade, okopplade som nu kopplats, osv.)
            todo = [h for h in self.hosts.values() if h.needs_reboot and self.target_for(h)
                    and not ((st := self.store.get(h.id)) and st.state in ("pending", "rebooting"))]
            if not todo:
                await it.response.send_message("Inga hosts att fråga om – alla har redan en öppen fråga "
                                               "eller saknar VM/LXC (/reboots visar läget).", ephemeral=True)
                return
        await it.response.defer(ephemeral=True, thinking=True)
        log.info("%s skickade om omstartsfrågor för %s", it.user.display_name,
                 ", ".join(h.friendly_name for h in todo))
        lines = [await self.reask(h, skip_open=query is None)
                 for h in sorted(todo, key=lambda h: h.friendly_name.lower())]
        out = "\n".join(lines)
        await it.followup.send(out if len(out) <= 1900 else out[:1890] + "\n…", ephemeral=True)

    async def on_link(self, it: discord.Interaction, query: str, guest_ref: str):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Använd /link i <#{self.cfg.discord_channel_id}>.", ephemeral=True)
            return
        h = self.find_host(query)
        if not h:
            await it.response.send_message(f"Hittar ingen host som heter `{query}`.", ephemeral=True)
            return
        remote, _, vmid = guest_ref.rpartition(":")
        g = next((g for g in self.guests if g.remote == remote and str(g.vmid) == vmid), None)
        if not g:
            await it.response.send_message("Välj gästen i listan (hittar den inte i PDM).", ephemeral=True)
            return
        ref = (g.remote, g.vmid)
        other = {self.hosts[hid].friendly_name if hid in self.hosts else hid
                 for hid, r in self.store.links().items() if r == ref and hid != h.id}
        # även hosts som når gästen via namnmatchning – en gäst får bara ha en host
        other |= {o.friendly_name for o in self.hosts.values()
                  if o.id != h.id and (g2 := self.guest_for(o)) and (g2.remote, g2.vmid) == ref}
        if other:
            await it.response.send_message(
                f"{g.label} hör redan till {', '.join(sorted(other))} (koppling eller samma namn). "
                "Kör /unlink eller byt namn först.", ephemeral=True)
            return
        if err := self.invalidate_question(h):
            await it.response.send_message(err, ephemeral=True)
            return
        who = it.user.display_name
        self.store.set_link(h.id, g.remote, g.vmid, who)
        self.store.log(h.id, h.friendly_name, "linked", who, g.label)
        log.info("%s kopplade %s till %s", who, h.friendly_name, g.label)
        msg = f"🔗 {h.friendly_name} → {g.label}"
        if self.excluded(h):
            msg += "\n⚠️ Hosten/gästen är undantagen (EXCLUDE_HOSTS/PDM) – startas inte om av boten."
            await it.response.send_message(msg, ephemeral=True)
            return
        if not h.needs_reboot:
            await it.response.send_message(msg, ephemeral=True)
            return
        # skicka omstartsfrågan direkt (AI-sammanfattningen kan ta mer än Discords 3 s)
        await it.response.defer(ephemeral=True, thinking=True)
        msg += "\n" + await self.reask(h)
        await it.followup.send(msg[:1900], ephemeral=True)

    async def on_unlink(self, it: discord.Interaction, query: str):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Använd /unlink i <#{self.cfg.discord_channel_id}>.", ephemeral=True)
            return
        h = self.find_host(query)
        if not h or h.id not in self.store.links():
            await it.response.send_message(f"`{query}` har ingen manuell koppling.", ephemeral=True)
            return
        if err := self.invalidate_question(h):
            await it.response.send_message(err, ephemeral=True)
            return
        self.store.del_link(h.id)
        who = it.user.display_name
        self.store.log(h.id, h.friendly_name, "unlinked", who)
        log.info("%s tog bort kopplingen för %s", who, h.friendly_name)
        await it.response.send_message(f"Koppling borttagen för {h.friendly_name}. Namnmatchning gäller igen.",
                                       ephemeral=True)

    async def on_cleanup(self, it: discord.Interaction):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Använd /cleanup i <#{self.cfg.discord_channel_id}>.",
                                           ephemeral=True)
            return
        await it.response.defer(ephemeral=True, thinking=True)
        log.info("%s startade rensning av kanalen", it.user.display_name)
        try:
            n = await self.cleanup_channel()
        except discord.HTTPException as e:
            await it.followup.send(f"⚠️ Rensningen misslyckades: {e}"[:1900], ephemeral=True)
            return
        await it.followup.send(f"🧹 Raderade {n} meddelanden. Kvar: det som fortfarande behöver åtgärdas.",
                               ephemeral=True)

    async def on_reboots(self, it: discord.Interaction):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Använd /reboots i <#{self.cfg.discord_channel_id}>.",
                                           ephemeral=True)
            return
        rows = [(h, self.store.get(h.id), self.guest_for(h), self.excluded(h))
                for h in self.hosts.values() if h.needs_reboot]
        await it.response.send_message(embed=reboots_embed(rows, self.last_poll), ephemeral=True)

    async def on_poll(self, it: discord.Interaction):
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Använd /poll i <#{self.cfg.discord_channel_id}>.",
                                           ephemeral=True)
            return
        if self._poll_lock.locked():
            await it.response.send_message("En poll pågår redan – kolla /status om en stund.", ephemeral=True)
            return
        # en poll kan ta längre än Discords 3 s (AI-sammanfattningar), så skjut upp svaret
        await it.response.defer(ephemeral=True, thinking=True)
        log.info("%s startade manuell poll", it.user.display_name)
        if not await self.run_poll():
            await it.followup.send("En poll pågår redan – kolla /status om en stund.", ephemeral=True)
            return
        if self.last_poll_error:
            msg = f"⚠️ Pollen misslyckades: {self.last_poll_error}"
        else:
            hosts = list(self.hosts.values())
            msg = (f"✅ Klart: {len(hosts)} hosts, {sum(h.needs_reboot for h in hosts)} behöver omstart, "
                   f"{len(self.guests)} gäster i PDM.")
            if self.remote_errors:
                msg += f" ⚠️ Svarar inte: {', '.join(self.remote_errors)}."
        await it.followup.send(msg[:1900], ephemeral=True)

    def find_host(self, query: str) -> Host | None:
        q = query.strip().lower()
        for h in self.hosts.values():
            names = {h.friendly_name.lower(), h.hostname.lower(), h.hostname.split(".")[0].lower(), h.id}
            if q in names:
                return h
        return None

    async def on_status(self, it: discord.Interaction, query: str | None):
        # bara i bot-kanalen: den är privat, andra kanaler kanske inte är det
        if it.channel_id != self.cfg.discord_channel_id:
            await it.response.send_message(f"Använd /status i <#{self.cfg.discord_channel_id}>.",
                                           ephemeral=True)
            return
        if query:
            h = self.find_host(query)
            if not h:
                await it.response.send_message(f"Hittar ingen host som heter `{query}` (senaste poll).",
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

    # --- automatisk patchning via PatchMon ---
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
            log.exception("Kunde inte läsa status för patch-körningar")
        for h in hosts:
            st = self.store.get(h.id)
            if st and st.state == "rebooting":
                continue  # patcha inte mitt i en omstart
            if not should_patch(h, self.store.get_patch(h.id), now, self.cfg.auto_patch_cooldown_hours,
                                self.patch_excluded(h), self.cfg.auto_patch_retry_min,
                                self.cfg.auto_patch_retries):
                continue
            try:
                await self.start_patch(h)
            except PatchAuthError as e:
                log.error("Auto-patch: %s", e)
                return  # samma fel för alla hosts
            except PatchConflict:
                log.info("%s har redan en aktiv patch-körning i PatchMon", h.friendly_name)
            except PatchRefused as e:
                # försök inte igen förrän efter cooldown – annars samma fel varje poll
                log.warning("PatchMon vägrar patcha %s: %s", h.friendly_name, e)
                self.store.set_patch(h.id, h.friendly_name, None, "refused")
                self.store.log(h.id, h.friendly_name, "patch_refused", detail=str(e))
                try:
                    msg = await (await self.channel()).send(embed=status_embed(
                        patch_embed(h, ""), f"⚠️ PatchMon vägrar: {e}. Försöker igen om "
                        f"{self.cfg.auto_patch_cooldown_hours:g} h.", discord.Color.red()))
                    self.store.set_patch(h.id, h.friendly_name, None, "refused", msg.id)
                except discord.HTTPException as de:
                    log.warning("Kunde inte posta i Discord: %s", de)
            except Exception:
                log.exception("Kunde inte starta patchning av %s", h.friendly_name)

    async def start_patch(self, h: Host):
        prev = self.store.get_patch(h.id)
        attempt = prev.attempts + 1 if prev and retry_due(prev, self.cfg.auto_patch_retries) else 1
        if self.cfg.dry_run:
            log.info("[DRY_RUN] Skulle patcha %s (%d uppdateringar)", h.friendly_name, h.updates_count)
            msg = await (await self.channel()).send(embed=patch_embed(h, "", dry_run=True))
            # cooldown så dry-run inte spammar varje poll
            self.store.set_patch(h.id, h.friendly_name, None, "completed", msg.id)
            return
        d = await self.patcher.trigger(h.id, self.cfg.auto_patch_immediate)
        run_id = d["patch_run_id"]
        self.store.set_patch(h.id, h.friendly_name, run_id, "queued", attempts=attempt)
        self.store.log(h.id, h.friendly_name, "patch_triggered",
                       detail=run_id + (f" (försök {attempt})" if attempt > 1 else ""))
        run_at = d.get("run_at") or ""
        try:
            run_at = ts(datetime.fromisoformat(run_at.replace("Z", "+00:00")).timestamp())
        except ValueError:
            pass
        log.info("Startade patchning av %s (run %s, körs %s)", h.friendly_name, run_id, d.get("run_at"))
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
                    run = {"status": "cancelled", "error_message": "körningen finns inte längre i PatchMon"}
                else:
                    log.warning("Kunde inte läsa patch-körning %s för %s: %s", ps.run_id, ps.name, e)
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
                extra = " – omstart krävs, fråga kommer" if run.get("reboot_required") else ""
                await self.edit_message(ps.message_id, f"✅ Patchad{extra}", discord.Color.green())
                log.info("Patchning av %s klar", ps.name)
            else:
                text = f"⚠️ Patchning {status}: {err}"
                if apt:
                    text += f"\n```\n{apt}\n```"
                if status == "failed":
                    if retry_due(dataclasses.replace(ps, status=status), self.cfg.auto_patch_retries):
                        when = failed_at + self.cfg.auto_patch_retry_min * 60
                        text += f"\n🔁 Försöker igen {ts(when)} (om uppdateringar kvarstår)"
                    else:
                        when = failed_at + self.cfg.auto_patch_cooldown_hours * 3600
                        text += f"\nNästa försök {ts(when)}"
                await self.edit_message(ps.message_id, text, discord.Color.red())
                log.warning("Patchning av %s: %s %s | %s", ps.name, status, err, apt.replace("\n", " | "))

    async def handle_host(self, h: Host, now: float):
        st = self.store.get(h.id)
        action = decide(h.needs_reboot, st, self.target_for(h) is not None, now)
        if action == ASK:
            await self.ask(h, st)
        elif action == NOTIFY_UNMANAGED:
            if self.remote_errors:
                return  # gästen kan finnas på en remote som inte svarar just nu
            msg = await (await self.channel()).send(embed=unmanaged_embed(h, self.excluded(h)))
            self.store.upsert(h.id, h.friendly_name, "unmanaged", msg.id)
            self.store.log(h.id, h.friendly_name, "unmanaged")
            if st and self.cfg.cleanup_messages:
                await self.delete_message(st.message_id)  # ersatt av det nya
        elif action == RESOLVE:
            # villkorad övergång först så ett samtidigt Approve inte skrivs över
            if self.store.transition(h.id, st.state, "resolved"):
                self.store.log(h.id, h.friendly_name, "resolved")
                if self.cfg.cleanup_messages:
                    await self.delete_message(st.message_id)  # klar – kanalen visar bara det som återstår
                else:
                    await self.edit_message(st.message_id, "✅ Behöver inte längre startas om",
                                            discord.Color.green())

    async def ask(self, h: Host, prev):
        reminder = prev is not None and prev.state in ("declined", "rebooted")
        try:
            system = await self.pm.system(h.id)
        except Exception as e:
            log.warning("Kunde inte hämta system-info för %s: %s", h.friendly_name, e)
            system = {}
        summary = await self.ai.summarize(h, system)
        # registrera före sändning (message_id=None tills den är skickad). Villkorat: har state ändrats
        # under AI-väntan (t.ex. Approve på gamla frågan) skickas inget.
        if not self.store.claim_pending(h.id, h.friendly_name, prev):
            log.info("State för %s ändrades under förberedelsen – skickar ingen ny fråga", h.friendly_name)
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
                await self.delete_message(old_id)  # gammal fråga/status ersatt av den nya
            elif prev.state == "pending":
                await self.edit_message(old_id, "Ersatt av en ny fråga", discord.Color.light_grey())
        log.info("Frågade om omstart av %s", h.friendly_name)
        return True

    async def delete_message(self, message_id: int | None):
        if not message_id:
            return
        try:
            await (await self.channel()).get_partial_message(message_id).delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            log.warning("Kunde inte radera meddelande %s: %s", message_id, e)

    def keep_message_ids(self) -> set[int]:
        """Meddelanden som fortfarande är aktuella: öppna omstartsärenden + senaste patch per host."""
        ids = {s.message_id for s in self.store.all_active()}
        ids |= {p.message_id for p in self.store.all_patches()}
        ids.add(self.outage_msg_id)
        return {i for i in ids if i}

    async def cleanup_channel(self) -> int:
        """Radera botens egna meddelanden som inte längre är aktuella.

        Kandidaterna väljs under poll-låset, så en fråga som just skickas (message_id ännu inte
        sparat) inte räknas som inaktuell. Ett meddelande som en gång blivit inaktuellt blir aldrig
        aktuellt igen, så själva raderingen (långsam vid rate limits) sker utanför låset.
        """
        async with self._poll_lock:
            keep = self.keep_message_ids()
            ch = await self.channel()
            stale = [m async for m in ch.history(limit=None)
                     if m.author.id == self.user.id and m.id not in keep]
        deleted = 0
        for m in stale:
            if m.id in self.keep_message_ids():
                continue  # extra säkerhet
            try:
                await m.delete()
                deleted += 1
            except discord.NotFound:
                pass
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
            log.warning("Kunde inte redigera meddelande %s: %s", message_id, e)

    async def on_reboot_button(self, it: discord.Interaction, action: str, host_id: str):
        st = self.store.get(host_id)
        # bara exakt den fråga som är sparad – inte äldre frågor som ligger kvar i kanalen
        if not st or st.message_id is None or st.message_id != it.message.id:
            await it.response.send_message("Frågan är inte längre aktuell.", ephemeral=True)
            return
        who = it.user.display_name
        old = it.message.embeds[0] if it.message.embeds else None

        if action == "decline":
            remind_at = time.time() + self.cfg.remind_hours * 3600
            if not self.store.transition(host_id, "pending", "declined", remind_at):
                await it.response.send_message("Redan hanterad.", ephemeral=True)
                return
            self.store.log(host_id, st.name, "declined", who)
            await it.response.edit_message(
                embed=status_embed(old, f"❌ Nekad av {who}. Påminner {ts(remind_at)}",
                                   discord.Color.red()), view=None)
            log.info("%s nekade omstart av %s", who, st.name)
            return

        host = self.hosts.get(host_id)
        target = self.target_for(host) if host else None
        if not target:
            await it.response.send_message("Hittar ingen unik VM/LXC i Proxmox med det namnet.", ephemeral=True)
            return
        # namnmatchning kan bli tvetydig när remotes saknas – en manuell koppling (remote+vmid) kan inte det
        if self.remote_errors and host_id not in self.store.links():
            await it.response.send_message(
                f"PDM-remotes svarar inte ({', '.join(self.remote_errors)}) – kan inte garantera att "
                "rätt gäst matchas. Försök igen senare.", ephemeral=True)
            return
        if not self.store.transition(host_id, "pending", "rebooting"):
            await it.response.send_message("Redan hanterad.", ephemeral=True)
            return
        self.store.log(host_id, st.name, "approved", who)
        log.info("%s godkände omstart av %s", who, st.name)
        # starta jobbet oberoende av om Discord-redigeringen lyckas
        self._spawn(self.do_reboot(host_id, st.name, it.message.id, target, who))
        try:
            await it.response.edit_message(
                embed=status_embed(old, f"🔄 Godkänd av {who} – startar om...", discord.Color.blurple()),
                view=None)
        except discord.HTTPException as e:
            log.warning("Kunde inte uppdatera meddelandet: %s", e)

    async def do_reboot(self, host_id, name, message_id, target, who):
        try:
            host = self.hosts.get(host_id)
            result = await reboot(self.pdm, target, host.ip if host else "",
                                  self.cfg.reboot_timeout_min, self.cfg.dry_run)
        except Exception as e:
            log.error("Omstart av %s misslyckades: %s", name, e)
            self.store.log(host_id, name, "reboot_failed", who, str(e))
            self.store.transition(host_id, "rebooting", "declined", time.time())  # ny fråga nästa poll
            await self.edit_message(message_id, f"⚠️ Omstart misslyckades: {e}", discord.Color.red())
            return
        grace = time.time() + self.cfg.post_reboot_grace_hours * 3600
        self.store.transition(host_id, "rebooting", "rebooted", grace)
        self.store.log(host_id, name, "rebooted", who, result)
        await self.edit_message(message_id, f"✅ {result} (godkänd av {who})", discord.Color.green())
        log.info("%s: %s", name, result)


def main():
    cfg = cfgmod.load()
    Bot(cfg).run(cfg.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
