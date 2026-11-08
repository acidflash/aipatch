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
