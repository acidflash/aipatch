import asyncio
import logging
import time

import discord

from . import config as cfgmod
from .ai import Summarizer
from .discord_ui import (RebootButton, ask_embed, ask_view, status_embed, ts,
                         unmanaged_embed)
from .logic import ASK, NOTIFY_UNMANAGED, RESOLVE, decide
from .patchmon import Host, PatchMon
from .proxmox import PDM, Guest, find_guest, reboot
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("aipatch")


# Boten använder inte röst – tysta varningen om PyNaCl
discord.VoiceClient.warn_nacl = False


class Bot(discord.Client):
    def __init__(self, cfg: cfgmod.Config):
        super().__init__(intents=discord.Intents.default())
        self.cfg = cfg
        self.store = Store(cfg.db_path)
        self.pm = PatchMon(cfg.patchmon_url, cfg.patchmon_key, cfg.patchmon_secret)
        self.ai = Summarizer(cfg.ollama_url, cfg.ollama_model)
        self.pdm = PDM(cfg.pdm_url, cfg.pdm_token_id, cfg.pdm_token_secret, cfg.pdm_verify)
        self.guests: list[Guest] = []
        self.remote_errors: list[str] = []
        self.hosts: dict[str, Host] = {}
        self._tasks: set[asyncio.Task] = set()

    async def setup_hook(self):
        self.add_dynamic_items(RebootButton)
        # Omstart som avbröts av att boten själv startades om: vänta grace och fråga igen vid behov
        for st in self.store.all_active():
            if st.state == "rebooting":
                self.store.transition(st.host_id, "rebooting", "rebooted",
                                      time.time() + self.cfg.post_reboot_grace_hours * 3600)
        self._spawn(self.poll_loop())

    def _spawn(self, coro):
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def excluded(self, host: Host) -> bool:
        names = {n.lower() for n in (host.hostname, host.hostname.split(".")[0], host.friendly_name) if n}
        g = find_guest(host, self.guests)
        if g:
            names.add(g.name.lower())
        return bool(names & self.cfg.exclude_hosts)

    def target_for(self, host: Host) -> Guest | None:
        if self.excluded(host):
            return None
        return find_guest(host, self.guests)

    async def channel(self) -> discord.abc.Messageable:
        return self.get_channel(self.cfg.discord_channel_id) or await self.fetch_channel(
            self.cfg.discord_channel_id)

    async def poll_loop(self):
        await self.wait_until_ready()
        log.info("Startad. DRY_RUN=%s, AI=%s, PDM=%s, undantagna=%s", self.cfg.dry_run,
                 self.cfg.ollama_model if self.cfg.ollama_url else "av", self.cfg.pdm_url,
                 ",".join(sorted(self.cfg.exclude_hosts)) or "-")
        while not self.is_closed():
            try:
                await self.poll_once()
            except Exception:
                log.exception("Poll misslyckades")
            await asyncio.sleep(self.cfg.poll_interval_min * 60)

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
        elif action == RESOLVE:
            # villkorad övergång först så ett samtidigt Approve inte skrivs över
            if self.store.transition(h.id, st.state, "resolved"):
                self.store.log(h.id, h.friendly_name, "resolved")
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
        # registrera före sändning så ett snabbt klick inte avvisas; återställ om sändningen faller
        self.store.upsert(h.id, h.friendly_name, "pending", None)
        try:
            msg = await (await self.channel()).send(embed=ask_embed(h, summary, reminder,
                                                                      self.target_for(h)),
                                                    view=ask_view(h.id))
        except Exception:
            if prev:
                self.store.upsert(prev.host_id, prev.name, prev.state, prev.message_id, prev.remind_at)
            else:
                self.store.db.execute("DELETE FROM host_state WHERE host_id=?", (h.id,))
            raise
        self.store.set_message(h.id, msg.id)
        self.store.log(h.id, h.friendly_name, "asked", detail="reminder" if reminder else "")
        log.info("Frågade om omstart av %s", h.friendly_name)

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
        if not st or st.message_id not in (it.message.id, None):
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
        if self.remote_errors:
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
