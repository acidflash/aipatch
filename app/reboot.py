import asyncio
import logging
import time

import asyncssh

from .config import SSHTarget

log = logging.getLogger(__name__)
REBOOT_CMD = "sudo -n /usr/bin/systemctl reboot"


class RebootError(Exception):
    pass


async def _connect(t: SSHTarget, key, known_hosts: str):
    return await asyncio.wait_for(asyncssh.connect(
        t.host, port=t.port, username=t.user, client_keys=[key], known_hosts=known_hosts,
        agent_path=None,
    ), timeout=15)


def load_key(path: str, passphrase: str | None = None):
    try:
        return asyncssh.read_private_key(path, passphrase)
    except (OSError, asyncssh.KeyImportError, asyncssh.KeyEncryptionError) as e:
        raise RebootError(f"Kan inte läsa SSH-nyckel {path}: {e}") from e


async def _ids(t: SSHTarget, key: str, known_hosts: str) -> tuple[str, str]:
    """(boot_id, machine_id)"""
    async with await _connect(t, key, known_hosts) as c:
        r = await c.run("cat /proc/sys/kernel/random/boot_id /etc/machine-id", check=True, timeout=15)
        lines = str(r.stdout).split()
        return lines[0].strip(), (lines[1].strip() if len(lines) > 1 else "")


async def _boot_id(t: SSHTarget, key: str, known_hosts: str) -> str:
    return (await _ids(t, key, known_hosts))[0]


def norm_mid(s: str) -> str:
    return s.strip().lower().replace("-", "")


async def reboot(t: SSHTarget, key: str, known_hosts: str, timeout_min: float,
                 dry_run: bool, expected_machine_id: str) -> str:
    """Verifierar att det är rätt burk (machine-id från PatchMon), startar om och
    väntar tills den är uppe med nytt boot_id."""
    if not expected_machine_id:
        raise RebootError("PatchMon saknar machine_id för hosten – vägrar starta om")
    before, mid = await _ids(t, key, known_hosts)
    if norm_mid(mid) != norm_mid(expected_machine_id):
        raise RebootError(f"Fel burk på {t.host}: machine-id {mid[:8]}… ≠ PatchMon "
                          f"{expected_machine_id[:8]}…")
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
