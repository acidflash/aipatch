from types import SimpleNamespace

import discord
import pytest

from app.patchmon import Host
from tests.test_poll import make_bot

BOT_ID = 999


class FakeMsg:
    def __init__(self, mid, author, channel):
        self.id, self.author, self._ch = mid, SimpleNamespace(id=author), channel

    async def delete(self):
        self._ch.deleted.append(self.id)


class FakeChannel:
    def __init__(self, msgs):
        self.deleted: list[int] = []
        self.msgs = [FakeMsg(m, a, self) for m, a in msgs]
        self.next_id = 100

    async def history(self, limit=None):
        for m in self.msgs:
            yield m

    def get_partial_message(self, mid):
        return FakeMsg(mid, BOT_ID, self)

    async def send(self, **kw):
        self.next_id += 1
        return SimpleNamespace(id=self.next_id)


def bot_with(tmp_path, ch):
    bot = make_bot(tmp_path)

    async def channel():
        return ch

    bot.channel = channel
    bot._connection.user = SimpleNamespace(id=BOT_ID)
    return bot


def host(needs_reboot=True):
    return Host("h1", "web01.lan", "web01", "10.0.0.1", needs_reboot, 1, 0, "debian")


@pytest.mark.asyncio
async def test_cleanup_keeps_active_and_other_users(tmp_path):
    # 1 = aktiv fråga, 2 = löst host, 3 = gammal påminnelse, 4 = senaste patch, 5 = annan användare
    ch = FakeChannel([(1, BOT_ID), (2, BOT_ID), (3, BOT_ID), (4, BOT_ID), (5, 123)])
    bot = bot_with(tmp_path, ch)
    bot.store.upsert("a", "a", "pending", 1)
    bot.store.upsert("b", "b", "resolved", 2)
    bot.store.set_patch("a", "a", "r1", "completed", 4)
    assert await bot.cleanup_channel() == 2
    assert sorted(ch.deleted) == [2, 3]


@pytest.mark.asyncio
async def test_resolve_deletes_message(tmp_path):
    ch = FakeChannel([])
    bot = bot_with(tmp_path, ch)
    bot.store.upsert("h1", "web01", "rebooted", 42, 0)
    await bot.handle_host(host(needs_reboot=False), 1.0)
    assert bot.store.get("h1").state == "resolved"
    assert ch.deleted == [42]


@pytest.mark.asyncio
async def test_resolve_edits_when_cleanup_disabled(tmp_path):
    ch = FakeChannel([])
    bot = bot_with(tmp_path, ch)
    bot.cfg = bot.cfg.__class__(**{**bot.cfg.__dict__, "cleanup_messages": False})
    edited = []

    async def edit(mid, text, color):
        edited.append(mid)

    bot.edit_message = edit
    bot.store.upsert("h1", "web01", "rebooted", 42, 0)
    await bot.handle_host(host(needs_reboot=False), 1.0)
    assert ch.deleted == [] and edited == [42]


@pytest.mark.asyncio
async def test_reminder_replaces_old_question(tmp_path, monkeypatch):
    ch = FakeChannel([])
    bot = bot_with(tmp_path, ch)
    h = host()
    bot.target_for = lambda _h: object()

    async def system(_id):
        return {}

    async def summarize(_h, _s):
        return "ok"

    bot.pm.system = system
    bot.ai.summarize = summarize
    monkeypatch.setattr("app.main.ask_embed", lambda *a, **k: discord.Embed())
    bot.store.upsert("h1", "web01", "declined", 42, 0)
    await bot.handle_host(h, 1.0)
    st = bot.store.get("h1")
    assert st.state == "pending" and st.message_id == 101
    assert ch.deleted == [42]


def test_link_makes_unmanaged_host_managed(tmp_path):
    from app.proxmox import Guest
    bot = make_bot(tmp_path)
    h = host()
    bot.guests = [Guest("pve2", 205, "lxc", "annat-namn", "n", "running")]
    assert bot.target_for(h) is None
    bot.store.set_link(h.id, "pve2", 205, "jonas")
    assert bot.target_for(h).vmid == 205
    assert bot.store.del_link(h.id) and not bot.store.del_link(h.id)
    assert bot.target_for(h) is None


def test_link_respects_exclude(tmp_path):
    from app.proxmox import Guest
    bot = make_bot(tmp_path)
    bot.cfg = bot.cfg.__class__(**{**bot.cfg.__dict__, "exclude_hosts": frozenset({"annat-namn"})})
    bot.guests = [Guest("pve2", 205, "lxc", "annat-namn", "n", "running")]
    bot.store.set_link("h1", "pve2", 205, "jonas")
    assert bot.excluded(host()) and bot.target_for(host()) is None


def test_link_change_invalidates_pending_question(tmp_path):
    bot = make_bot(tmp_path)
    edits = []

    async def edit(mid, text, color):
        edits.append(mid)

    bot.edit_message = edit
    bot._spawn = lambda coro: coro.close()  # kör inte Discord-anropet i testet
    bot.store.upsert("h1", "web01", "pending", 42)
    assert bot.invalidate_question(host()) is None
    st = bot.store.get("h1")
    assert st.state == "declined" and st.remind_at == 0  # gamla Approve avvisas, ny fråga nästa poll
    bot.store.upsert("h1", "web01", "rebooting", 42)
    assert "pågår" in bot.invalidate_question(host())


def test_linked_guest_is_not_name_matched_by_other_host(tmp_path):
    from app.patchmon import Host
    from app.proxmox import Guest
    bot = make_bot(tmp_path)
    g = Guest("pve1", 100, "qemu", "web01", "n", "running")
    bot.guests = [g]
    other = Host("h2", "db01.lan", "db01", "", True, 0, 0, "")
    bot.store.set_link("h2", "pve1", 100, "jonas")
    assert bot.guest_for(other) == g
    assert bot.guest_for(host()) is None  # web01 namnmatchar inte längre en gäst som är kopplad bort


def test_two_hosts_same_name_get_no_target(tmp_path):
    from app.patchmon import Host
    from app.proxmox import Guest
    bot = make_bot(tmp_path)
    bot.guests = [Guest("pve1", 100, "qemu", "web01", "n", "running")]
    a = Host("a", "web01.lan", "web01", "", True, 0, 0, "")
    b = Host("b", "web01.other", "web01", "", True, 0, 0, "")
    bot.hosts = {"a": a, "b": b}
    assert bot.guest_for(a) is None and bot.guest_for(b) is None
    bot.store.set_link("b", "pve1", 100, "jonas")  # löses med /link
    assert bot.guest_for(b).vmid == 100 and bot.guest_for(a) is None
