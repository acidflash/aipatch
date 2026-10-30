import asyncio
import logging
import time

import asyncssh

from .config import SSHTarget

log = logging.getLogger(__name__)
REBOOT_CMD = "sudo -n /usr/bin/systemctl reboot"


class RebootError(Exception):
    pass


async def _connect(t: SSHTarget, key: str, known_hosts: str):
    return await asyncio.wait_for(asyncssh.connect(
        t.host, port=t.port, username=t.user, client_keys=[key], known_hosts=known_hosts,
    ), timeout=15)


async def _boot_id(t: SSHTarget, key: str, known_hosts: str) -> str:
    async with await _connect(t, key, known_hosts) as c:
        r = await c.run("cat /proc/sys/kernel/random/boot_id", check=True, timeout=15)
        return str(r.stdout).strip()


async def reboot(t: SSHTarget, key: str, known_hosts: str, timeout_min: float,
                 dry_run: bool) -> str:
    """Startar om och väntar tills burken är uppe med nytt boot_id."""
    before = await _boot_id(t, key, known_hosts)
    if dry_run:
        return f"DRY_RUN: skulle köra `{REBOOT_CMD}` på {t.user}@{t.host} (boot_id {before[:8]})"

    try:
        async with await _connect(t, key, known_hosts) as c:
            r = await c.run(REBOOT_CMD, timeout=30)
            # >0 = kommandot nekades (t.ex. sudo); -1/None = kanalen stängdes, verifieras via boot_id
            if r.exit_status is not None and r.exit_status > 0:
                raise RebootError(f"exit {r.exit_status}: {str(r.stderr).strip()[:300]}")
    except (asyncssh.ConnectionLost, asyncssh.DisconnectError, asyncio.TimeoutError,
            asyncssh.TimeoutError, ConnectionResetError):
        pass  # anslutningen bryts när burken går ner = förväntat

    deadline = time.monotonic() + timeout_min * 60
    await asyncio.sleep(20)
    while time.monotonic() < deadline:
        try:
            after = await _boot_id(t, key, known_hosts)
            if after != before:
                return "Uppe igen efter omstart."
        except (OSError, asyncssh.Error, asyncio.TimeoutError):
            pass
        await asyncio.sleep(10)
    raise RebootError(f"Inte uppe med nytt boot_id inom {timeout_min:g} min")
