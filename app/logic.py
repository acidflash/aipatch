"""Ren beslutslogik (testbar utan Discord/PatchMon)."""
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


def resolve_target(host, all_hosts, targets: dict):
    """SSH-mål för en host. Matchar bara på hostname (inte friendly_name), kräver unikt
    hostname i PatchMon och – om satt – att patchmon_id i hosts.yml stämmer."""
    name = (host.hostname or "").lower()
    t = targets.get(name)
    if not t:
        return None
    if t.patchmon_id:
        return t if t.patchmon_id == host.id else None
    if sum(1 for h in all_hosts if (h.hostname or "").lower() == name) != 1:
        return None
    return t
