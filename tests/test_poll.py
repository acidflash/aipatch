import asyncio

import pytest

from app.config import Config
from app.main import Bot


def make_bot(tmp_path):
    cfg = Config(patchmon_url="http://pm", patchmon_key="k", patchmon_secret="s", discord_token="t",
                 discord_channel_id=1, ollama_url="", ollama_model="m", pdm_url="https://pdm",
                 pdm_token_id="a@pdm!b", pdm_token_secret="x", pdm_verify=True, exclude_hosts=frozenset(),
                 poll_interval_min=15, remind_hours=24, post_reboot_grace_hours=2, reboot_timeout_min=10,
                 dry_run=True, db_path=str(tmp_path / "db"))
    return Bot(cfg)


@pytest.mark.asyncio
async def test_concurrent_polls_do_not_overlap(tmp_path):
    bot = make_bot(tmp_path)
    calls = 0
    gate = asyncio.Event()

    async def slow_poll():
        nonlocal calls
        calls += 1
        await gate.wait()

    bot.poll_once = slow_poll
    first = asyncio.create_task(bot.run_poll())
    await asyncio.sleep(0)
    assert await bot.run_poll() is False  # andra försöket nekas medan första kör
    gate.set()
    assert await first is True
    assert calls == 1 and bot.last_poll is not None


@pytest.mark.asyncio
async def test_poll_error_is_recorded_and_cleared(tmp_path):
    bot = make_bot(tmp_path)

    async def boom():
        raise RuntimeError("nere")

    bot.poll_once = boom
    assert await bot.run_poll() is True
    assert bot.last_poll_error == "RuntimeError: nere"

    async def ok():
        pass

    bot.poll_once = ok
    await bot.run_poll()
    assert bot.last_poll_error == ""


@pytest.mark.asyncio
async def test_loop_waits_for_running_manual_poll(tmp_path):
    bot = make_bot(tmp_path)
    calls = 0
    gate = asyncio.Event()

    async def slow_poll():
        nonlocal calls
        calls += 1
        await gate.wait()

    async def ready():
        pass

    bot.poll_once = slow_poll
    bot.wait_until_ready = ready
    manual = asyncio.create_task(bot.run_poll())
    await asyncio.sleep(0)
    loop = asyncio.create_task(bot.poll_loop())
    for _ in range(20):
        await asyncio.sleep(0)  # loopen får inte snurra eller starta en egen poll
    assert calls == 1
    gate.set()
    await manual
    await asyncio.sleep(0.05)
    assert calls == 1  # manuella pollen räknas, nästa schemalagda om 15 min
    loop.cancel()


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, embed=None, **kw):
        self.sent.append(embed)

        class M:
            id = 4242
        return M()


@pytest.mark.asyncio
async def test_outage_alert_sent_once_and_cleared(tmp_path, monkeypatch):
    import httpx
    from app import main as mainmod
    bot = make_bot(tmp_path)
    bot.cfg = bot.cfg.__class__(**{**bot.cfg.__dict__, "poll_alert_min": 60})
    ch = FakeChannel()
    edited = []

    async def channel():
        return ch

    async def mark(mid):
        edited.append(mid)
        return len(edited) > 1  # första redigeringen misslyckas

    bot.channel = channel
    bot._mark_recovered = mark
    now = [1000.0]
    monkeypatch.setattr(mainmod.time, "time", lambda: now[0])

    async def down():
        raise httpx.ConnectTimeout("", request=httpx.Request("GET", "http://pm/hosts"))

    bot.poll_once = down
    await bot.run_poll()
    assert bot.last_poll_error == "ConnectTimeout (GET http://pm/hosts)"
    assert ch.sent == []  # inte förrän POLL_ALERT_MIN gått
    now[0] += 59 * 60
    await bot.run_poll()
    assert ch.sent == []
    now[0] += 60
    await bot.run_poll()
    await bot.run_poll()
    assert len(ch.sent) == 1 and bot.outage_msg_id == 4242
    assert 4242 in bot.keep_message_ids()
    assert bot.poll_fails == 4

    async def ok():
        pass

    # omstart mitt i avbrottet: tillståndet finns kvar, ingen dubblettvarning
    bot2 = make_bot(tmp_path)
    assert bot2.outage_msg_id == 4242 and bot2.poll_fails == 4 and bot2.poll_fail_since == 1000.0
    bot2.cfg = bot.cfg
    bot2.channel = channel
    bot2._mark_recovered = mark
    bot2.poll_once = down
    await bot2.run_poll()
    assert len(ch.sent) == 1 and bot2.poll_fails == 5

    bot2.poll_once = ok
    await bot2.run_poll()
    assert edited == [4242]
    assert bot2.outage_msg_id == 4242  # redigeringen misslyckades – försök igen
    assert bot2.poll_fail_since is None and bot2.last_poll_error == ""
    await bot2.run_poll()
    assert edited == [4242, 4242] and bot2.outage_msg_id is None
    assert make_bot(tmp_path).outage_msg_id is None


@pytest.mark.asyncio
async def test_alert_errors_do_not_escape_run_poll(tmp_path):
    bot = make_bot(tmp_path)

    async def down():
        raise RuntimeError("x")

    async def bad_alert():
        raise TimeoutError()

    bot.poll_once = down
    bot.maybe_alert_outage = bad_alert
    assert await bot.run_poll() is True and bot.last_poll is not None


def test_describe_error_plain():
    from app.main import describe_error
    assert describe_error(RuntimeError("nere")) == "RuntimeError: nere"
    assert describe_error(RuntimeError()) == "RuntimeError"
