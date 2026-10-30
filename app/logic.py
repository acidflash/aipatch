"""Ren beslutslogik (testbar utan Discord/PatchMon)."""
from .config import SSHTarget
from .store import HostState

ASK = "ask"
NOTIFY_UNMANAGED = "notify_unmanaged"
RESOLVE = "resolve"


def decide(needs_reboot: bool, st: HostState | None, managed: bool, now: float) -> str | None:
    if not needs_reboot:
        if st and st.state not in ("resolved", "rebooting"):
            return RESOLVE
        return None

    if st is None or st.state == "resolved":
        return ASK if managed else NOTIFY_UNMANAGED
    if st.state == "unmanaged":
        return ASK if managed else None
    if st.state in ("declined", "rebooted") and (st.remind_at or 0) <= now:
        return ASK if managed else NOTIFY_UNMANAGED
    return None



def resolve_target(host, ssh_user: str, ssh_port: int):
    """Alla PatchMon-hosts är tillåtna. SSH mot ip, annars hostname.
    Fel burk skyddas av strikt known_hosts-kontroll i reboot.py."""
    addr = host.ip or host.hostname
    if not addr:
        return None
    return SSHTarget(addr, ssh_port, ssh_user)
