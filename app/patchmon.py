from dataclasses import dataclass

import httpx


@dataclass
class Host:
    id: str
    hostname: str
    friendly_name: str
    ip: str
    needs_reboot: bool
    updates_count: int
    security_updates_count: int
    os: str


def parse_hosts(data: dict) -> list[Host]:
    out = []
    for h in data.get("hosts", []):
        out.append(Host(
            id=str(h["id"]),
            hostname=h.get("hostname") or "",
            friendly_name=h.get("friendly_name") or h.get("hostname") or "",
            ip=h.get("ip") or "",
            needs_reboot=h.get("needs_reboot") is True,
            updates_count=int(h.get("updates_count") or 0),
            security_updates_count=int(h.get("security_updates_count") or 0),
            os=f'{h.get("os_type") or ""} {h.get("os_version") or ""}'.strip(),
        ))
    return out


class PatchMon:
    def __init__(self, url: str, key: str, secret: str):
        self._c = httpx.AsyncClient(base_url=f"{url}/api/v1/api", auth=(key, secret), timeout=30)

    async def hosts(self) -> list[Host]:
        r = await self._c.get("/hosts", params={"include": "stats"})
        r.raise_for_status()
        return parse_hosts(r.json())

    async def info(self, host_id: str) -> dict:
        """machine_id, hostname, agent_version ..."""
        r = await self._c.get(f"/hosts/{host_id}/info")
        r.raise_for_status()
        return r.json()

    async def system(self, host_id: str) -> dict:
        """kernel_version, installed_kernel_version, reboot_reason, system_uptime ..."""
        r = await self._c.get(f"/hosts/{host_id}/system")
        r.raise_for_status()
        return r.json()

    async def close(self):
        await self._c.aclose()
