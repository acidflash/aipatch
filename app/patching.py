"""Automatisk patchning via PatchMons inbyggda patch-funktion.

Patch-endpoints finns bara i PatchMons interna API (inloggad användare, JWT), inte i
integrations-API:t med token. Boten loggar därför in med en egen PatchMon-användare.
När körningen faktiskt sker styrs av PatchMons patch-policy (immediate/delayed/fixed_time).
"""
import logging
from dataclasses import dataclass

import httpx

from .patchmon import Host

log = logging.getLogger(__name__)

# "refused" = PatchMon nekade att starta (t.ex. för gammal agent) – egen status, inte från PatchMon
TERMINAL = {"completed", "failed", "cancelled", "timed_out", "refused"}


class PatchAuthError(Exception):
    pass


class PatchConflict(Exception):
    """Hosten har redan en aktiv patch-körning."""


class PatchRefused(Exception):
    """PatchMon vägrar patcha hosten (400/422), t.ex. för gammal agent eller offline."""


@dataclass
class PatchState:
    host_id: str
    name: str
    run_id: str | None
    status: str
    message_id: int | None
    triggered_at: float


def should_patch(host: Host, prev: "PatchState | None", now: float, cooldown_h: float,
                 excluded: bool) -> bool:
    if excluded or host.updates_count <= 0:
        return False
    if prev is None:
        return True
    if prev.status not in TERMINAL:
        return False  # körning pågår
    # PatchMon kan flagga uppdateringar en stund efter körningen (ny rapport, hållna paket)
    return now - prev.triggered_at >= cooldown_h * 3600


class PatchClient:
    def __init__(self, url: str, username: str, password: str):
        self._user, self._pw = username, password
        self._token: str | None = None
        self._c = httpx.AsyncClient(base_url=f"{url}/api/v1", timeout=30)

    async def _login(self):
        r = await self._c.post("/auth/login", json={"username": self._user, "password": self._pw})
        if r.status_code in (400, 401, 403):
            raise PatchAuthError(f"PatchMon-inloggning nekad ({r.status_code}): {r.text[:200]}")
        r.raise_for_status()
        d = r.json()
        if d.get("requiresTfa") or not d.get("token"):
            raise PatchAuthError("PatchMon-användaren har 2FA – använd en användare utan 2FA för boten")
        self._token = d["token"]

    async def _req(self, method: str, path: str, **kw) -> httpx.Response:
        for attempt in (1, 2):
            if not self._token:
                await self._login()
            r = await self._c.request(method, path, headers={"Authorization": f"Bearer {self._token}"}, **kw)
            if r.status_code == 401 and attempt == 1:
                self._token = None  # utgången token: logga in igen
                continue
            return r
        return r

    async def trigger(self, host_id: str, immediate: bool) -> dict:
        body = {"host_id": host_id, "patch_type": "patch_all"}
        if immediate:
            body["schedule_override"] = "immediate"
        r = await self._req("POST", "/patching/trigger", json=body)
        if r.status_code == 409:
            raise PatchConflict(r.json().get("error", "aktiv körning finns"))
        if r.status_code == 403:
            raise PatchAuthError(f"Saknar behörighet can_manage_patching: {r.text[:200]}")
        if r.status_code in (400, 422):
            try:
                why = r.json().get("error") or r.text
            except ValueError:
                why = r.text
            raise PatchRefused(why[:300])
        if r.status_code >= 400:
            raise RuntimeError(f"PatchMon {r.status_code}: {r.text[:300]}")
        d = r.json()
        if not d.get("patch_run_id"):
            raise RuntimeError(f"PatchMon gav inget patch_run_id: {str(d)[:300]}")
        return d

    async def run(self, run_id: str) -> dict:
        r = await self._req("GET", f"/patching/runs/{run_id}")
        if r.status_code == 403:
            raise PatchAuthError(f"Saknar behörighet can_view_hosts: {r.text[:200]}")
        r.raise_for_status()
        return r.json()

    async def close(self):
        await self._c.aclose()
