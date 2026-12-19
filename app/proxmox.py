"""Reboot via the Proxmox Datacenter Manager (PDM) API.

PDM has no reboot endpoint, so use shutdown (ACPI) -> wait for stopped -> start -> wait for running.
Auth: Authorization: PDMAPIToken=<user@realm!tokenname>:<secret>
"""
import asyncio
import ipaddress
import logging
import re
import time
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)


class ProxmoxError(Exception):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


@dataclass(frozen=True)
class Guest:
    remote: str
    vmid: int
    type: str  # qemu | lxc
    name: str
    node: str | None
    status: str

    @property
    def label(self) -> str:
        kind = "VM" if self.type == "qemu" else "LXC"
        return f"{kind} {self.vmid} '{self.name}' on {self.remote}/{self.node or '?'}"


_ID_RE = re.compile(r"remote/(?P<remote>[^/]+)/guest/(?P<vmid>\d+)")


def remote_errors(data) -> list[str]:
    """Remotes PDM couldn't read. The guest list may be missing duplicates."""
    return [str(i.get("remote")) for i in data or []
            if isinstance(i, dict) and "resources" in i and i.get("error")]


def parse_resources(data) -> list[Guest]:
    """Accept both [{remote, resources:[...]}] and a flat list of resources."""
    out: list[Guest] = []

    def add(r: dict, remote: str | None):
        kind = str(r.get("type") or "").removeprefix("pve-")  # PDM: pve-qemu / pve-lxc
        if kind not in ("qemu", "lxc"):
            return
        m = _ID_RE.search(str(r.get("id", "")))
        rem = remote or (m["remote"] if m else None)
        vmid = r.get("vmid") or (m["vmid"] if m else None)
        if not rem or vmid is None:
            return
        if r.get("template"):
            return
        out.append(Guest(rem, int(vmid), kind, str(r.get("name") or ""),
                         r.get("node"), str(r.get("status") or "")))

    for item in data or []:
        if isinstance(item, dict) and isinstance(item.get("resources"), list):
            for r in item["resources"]:
                add(r, item.get("remote"))
        elif isinstance(item, dict):
            add(item, item.get("remote"))
    return out


def find_guest(host, guests: list[Guest], link: tuple[str, int] | None = None,
               taken: set[tuple[str, int]] = frozenset()) -> Guest | None:
    """Use the manual link (remote, vmid) if present. Otherwise find a unique guest matching
    the PatchMon hostname (short or FQDN) or friendly_name. If a linked guest is missing,
    return None without falling back to name matching. Skip guests in `taken` during name
    matching because they are manually linked to other hosts. Each guest has at most one host."""
    if link:
        return next((g for g in guests if (g.remote, g.vmid) == tuple(link)), None)
    names = {n.lower() for n in (host.hostname, host.hostname.split(".")[0], host.friendly_name) if n}
    hits = [g for g in guests if g.name.lower() in names and (g.remote, g.vmid) not in taken]
    return hits[0] if len(hits) == 1 else None


_IP_RE = re.compile(r"(?:^|,)ip6?=(?P<ip>[^,/]+)")


def config_ips(cfg: dict) -> set[str]:
    """Static IPs from ipconfigN (cloud-init, qemu) and netN (lxc)."""
    ips = set()
    for k, v in (cfg or {}).items():
        if re.fullmatch(r"(ipconfig|net)\d+", k) and isinstance(v, str):
            for m in _IP_RE.finditer(v):
                try:
                    ips.add(str(ipaddress.ip_address(m["ip"])))
                except ValueError:
                    pass  # dhcp, auto, manual
    return ips


class PDM:
    def __init__(self, url: str, token_id: str, secret: str, verify: bool | str = True):
        self._c = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/api2/json",
            headers={"Authorization": f"PDMAPIToken={token_id}:{secret}"},
            verify=verify, timeout=30)

    async def _req(self, method: str, path: str, **kw):
        r = await self._c.request(method, path, **kw)
        if r.status_code >= 400:
            raise ProxmoxError(f"PDM {method} {path}: HTTP {r.status_code} {r.text[:200]}", r.status_code)
        return r.json().get("data")

    async def guests(self) -> tuple[list[Guest], list[str]]:
        """(guests, remotes with errors)"""
        # PDM waits up to ~60 s for unresponsive remotes before replying
        data = await self._req("GET", "/resources/list", timeout=120)
        return parse_resources(data), remote_errors(data)

    def _base(self, g: Guest) -> str:
        return f"/pve/remotes/{g.remote}/{g.type}/{g.vmid}"

    def _node(self, g: Guest) -> dict:
        return {"node": g.node} if g.node else {}

    async def config(self, g: Guest) -> dict:
        # PDM requires state (active = current config, pending = unapplied changes)
        return await self._req("GET", f"{self._base(g)}/config",
                               params={"state": "active", **self._node(g)}) or {}

    async def status(self, g: Guest) -> dict:
        return await self._req("GET", f"{self._base(g)}/status", params=self._node(g)) or {}

    async def action(self, g: Guest, action: str):
        return await self._req("POST", f"{self._base(g)}/{action}", json=self._node(g))

    async def close(self):
        await self._c.aclose()


async def _wait_status(pdm: PDM, g: Guest, want: str, deadline: float, poll: float):
    while time.monotonic() < deadline:
        try:
            st = await pdm.status(g)
            if st.get("status") == want:
                return st
        except (ProxmoxError, httpx.HTTPError) as e:
            log.info("Waiting for %s: %s", g.label, e)
        await asyncio.sleep(poll)
    raise ProxmoxError(f"{g.label} did not reach '{want}' in time")


async def reboot(pdm: PDM, g: Guest, host_ip: str, timeout_min: float, dry_run: bool,
                 poll: float = 5) -> str:
    ips = config_ips(await pdm.config(g))
    if ips and host_ip and host_ip not in ips:
        raise ProxmoxError(f"IP mismatch: PatchMon {host_ip}, Proxmox {', '.join(sorted(ips))} ({g.label})")
    verified = "IP verified" if ips and host_ip in ips else "Cannot verify IP (DHCP)"

    st = await pdm.status(g)
    if st.get("status") != "running":
        raise ProxmoxError(f"{g.label} is not running (status {st.get('status')})")
    if dry_run:
        return f"DRY_RUN: would run shutdown + start on {g.label}, {verified}"

    deadline = time.monotonic() + timeout_min * 60
    try:
        await pdm.action(g, "shutdown")
    except ProxmoxError as e:
        if e.status and 400 <= e.status < 500:
            # denied (e.g. insufficient permissions) – guest unchanged
            if "Permission check failed" in str(e):
                raise ProxmoxError(f"Proxmox denied shutdown of {g.label} – the PDM token on remote "
                                   f"'{g.remote}' lacks VM.PowerMgmt. Guest unchanged.") from None
            raise ProxmoxError(f"Shutdown of {g.label} denied: {e}. Guest unchanged.") from None
        log.warning("Shutdown request for %s returned an error: %s", g.label, e)  # 5xx: request may have been accepted
    except httpx.HTTPError as e:
        # The request may have succeeded despite the error – wait and see
        log.warning("Shutdown request for %s returned an error: %s", g.label, e)
    try:
        await _wait_status(pdm, g, "stopped", deadline, poll)
    except ProxmoxError:
        # The guest may still be shutting down – check again to avoid leaving it powered off
        try:
            await _wait_status(pdm, g, "stopped", time.monotonic() + 300, poll)
        except ProxmoxError:
            raise ProxmoxError(f"{g.label} did not shut down within {timeout_min:g}+5 min – "
                               "check manually in Proxmox") from None
    last = None
    for attempt in range(3):
        try:
            await pdm.action(g, "start")
            await _wait_status(pdm, g, "running", time.monotonic() + 180, poll)
            return f"Rebooted: {g.label}, {verified}"
        except (ProxmoxError, httpx.HTTPError) as e:
            last = e
            log.warning("Failed to start %s (attempt %d): %s", g.label, attempt + 1, e)
            await asyncio.sleep(poll * 2)
    raise ProxmoxError(f"🚨 {g.label} is POWERED OFF – startup failed: {last}")
