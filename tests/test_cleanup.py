from datetime import timedelta
from types import SimpleNamespace

import discord
import pytest

from app.patchmon import Host
from tests.test_poll import make_bot

BOT_ID = 999


class FakeMsg:
    def __init__(self, mid, author, channel, age_days=0):
        self.id, self.author, self._ch = mid, SimpleNamespace(id=author), channel
        self.created_at = discord.utils.utcnow() - timedelta(days=age_days)

    async def delete(self):
        self._ch.deleted.append(self.id)


class FakeChannel:
    def __init__(self, msgs):
        self.deleted: list[int] = []
        self.bulk_calls: list[list[int]] = []
        self.msgs = [FakeMsg(*m[:2], self, *m[2:]) for m in msgs]
        self.next_id = 100

    async def delete_messages(self, msgs):
        assert len(msgs) <= 100
        assert all(m.created_at > discord.utils.utcnow() - timedelta(days=14) for m in msgs)
        self.bulk_calls.append([m.id for m in msgs])
        self.deleted.extend(m.id for m in msgs)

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
    # 1 = active request, 2 = resolved host, 3 = old reminder, 4 = latest patch, 5 = another user
    ch = FakeChannel([(1, BOT_ID), (2, BOT_ID), (3, BOT_ID), (4, BOT_ID), (5, 123)])
    bot = bot_with(tmp_path, ch)
    bot.store.upsert("a", "a", "pending", 1)
    bot.store.upsert("b", "b", "resolved", 2)
    bot.store.set_patch("a", "a", "r1", "completed", 4)
    assert await bot.cleanup_channel() == 2
    assert sorted(ch.deleted) == [2, 3]


@pytest.mark.asyncio
async def test_cleanup_bulk_deletes_recent_and_paces_old(tmp_path, monkeypatch):
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr("app.main.asyncio.sleep", fake_sleep)
    recent = [(i, BOT_ID) for i in range(1, 151)]
    old = [(1000, BOT_ID, 20), (1001, BOT_ID, 30)]
    ch = FakeChannel(recent + old)
    bot = bot_with(tmp_path, ch)
    assert await bot.cleanup_channel() == 152
    assert [len(c) for c in ch.bulk_calls] == [100, 50]
    assert sorted(ch.deleted) == list(range(1, 151)) + [1000, 1001]
    assert len(sleeps) == 2  # only the old messages are deleted one by one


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
    bot._spawn = lambda coro: coro.close()  # skip the Discord call in this test
    bot.store.upsert("h1", "web01", "pending", 42)
    assert bot.invalidate_question(host()) is None
    st = bot.store.get("h1")
    assert st.state == "declined" and st.remind_at == 0  # reject the old Approve button and ask again on the next poll
    bot.store.upsert("h1", "web01", "rebooting", 42)
    assert "in progress" in bot.invalidate_question(host())


def test_linked_guest_is_not_name_matched_by_other_host(tmp_path):
    from app.patchmon import Host
    from app.proxmox import Guest
    bot = make_bot(tmp_path)
    g = Guest("pve1", 100, "qemu", "web01", "n", "running")
    bot.guests = [g]
    other = Host("h2", "db01.lan", "db01", "", True, 0, 0, "")
    bot.store.set_link("h2", "pve1", 100, "jonas")
    assert bot.guest_for(other) == g
    assert bot.guest_for(host()) is None  # web01 no longer matches an unlinked guest by name


def test_two_hosts_same_name_get_no_target(tmp_path):
    from app.patchmon import Host
    from app.proxmox import Guest
    bot = make_bot(tmp_path)
    bot.guests = [Guest("pve1", 100, "qemu", "web01", "n", "running")]
    a = Host("a", "web01.lan", "web01", "", True, 0, 0, "")
    b = Host("b", "web01.other", "web01", "", True, 0, 0, "")
    bot.hosts = {"a": a, "b": b}
    assert bot.guest_for(a) is None and bot.guest_for(b) is None
    bot.store.set_link("b", "pve1", 100, "jonas")  # resolved with /link
    assert bot.guest_for(b).vmid == 100 and bot.guest_for(a) is None


def _askable(bot, monkeypatch):
    async def system(_id):
        return {}

    async def summarize(_h, _s):
        return "ok"

    bot.pm.system = system
    bot.ai.summarize = summarize
    monkeypatch.setattr("app.main.ask_embed", lambda *a, **k: discord.Embed())


@pytest.mark.asyncio
async def test_reask_overrides_decline_and_replaces_message(tmp_path, monkeypatch):
    from app.proxmox import Guest
    ch = FakeChannel([])
    bot = bot_with(tmp_path, ch)
    _askable(bot, monkeypatch)
    bot.guests = [Guest("pve1", 100, "qemu", "web01", "n", "running")]
    bot.store.upsert("h1", "web01", "declined", 42, 9e12)  # reminder far in the future
    assert "sent" in await bot.reask(host())
    st = bot.store.get("h1")
    assert st.state == "pending" and st.message_id == 101 and ch.deleted == [42]


@pytest.mark.asyncio
async def test_reask_refusals(tmp_path, monkeypatch):
    from app.proxmox import Guest
    ch = FakeChannel([])
    bot = bot_with(tmp_path, ch)
    _askable(bot, monkeypatch)
    assert "/link" in await bot.reask(host())  # no guest
    assert "does not need" in await bot.reask(host(needs_reboot=False))
    bot.guests = [Guest("pve1", 100, "qemu", "web01", "n", "running")]
    bot.store.upsert("h1", "web01", "rebooting", 42)
    assert "in progress" in await bot.reask(host())
    assert ch.next_id == 100  # nothing sent


def test_claim_pending_is_conditional(tmp_path):
    from app.store import Store
    s = Store(str(tmp_path / "db"))
    assert s.claim_pending("h", "web", None) and not s.claim_pending("h", "web", None)
    s.set_message("h", 7)
    prev = s.get("h")
    s.transition("h", "pending", "rebooting")  # Approve won the race
    assert not s.claim_pending("h", "web", prev)
    assert s.get("h").state == "rebooting"
    s.upsert("h", "web", "declined", 7, 5.0)
    prev = s.get("h")
    assert s.claim_pending("h", "web", prev)
    s.release_pending("h", prev)
    assert (s.get("h").state, s.get("h").message_id) == ("declined", 7)


@pytest.mark.asyncio
async def test_ask_aborts_if_approved_during_ai(tmp_path, monkeypatch):
    from app.proxmox import Guest
    ch = FakeChannel([])
    bot = bot_with(tmp_path, ch)
    _askable(bot, monkeypatch)
    bot.guests = [Guest("pve1", 100, "qemu", "web01", "n", "running")]
    bot.store.upsert("h1", "web01", "pending", 42)

    async def slow_summary(_h, _s):
        bot.store.transition("h1", "pending", "rebooting")  # click the old request while waiting for the AI
        return "ok"

    bot.ai.summarize = slow_summary
    assert "handled" in await bot.reask(host())
    assert bot.store.get("h1").state == "rebooting" and ch.next_id == 100 and ch.deleted == []


@pytest.mark.asyncio
async def test_old_button_rejected_while_new_question_is_sent(tmp_path):
    bot = make_bot(tmp_path)
    bot.store.claim_pending("h1", "web01", None)  # message_id None = sending a new request
    sent = []

    async def send_message(text, ephemeral):
        sent.append(text)

    it = SimpleNamespace(message=SimpleNamespace(id=42, embeds=[]),
                         response=SimpleNamespace(send_message=send_message))
    await bot.on_reboot_button(it, "approve", "h1")  # an older request (41/42…) while sending
    bot.store.set_message("h1", 43)
    await bot.on_reboot_button(it, "approve", "h1")  # old request after sending
    assert sent == ["This request is no longer active."] * 2 and bot.store.get("h1").state == "pending"
