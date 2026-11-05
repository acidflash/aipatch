import json

import httpx
import pytest

from app.patching import (PatchAuthError, PatchClient, PatchConflict, PatchState,
                          should_patch)
from app.patchmon import parse_hosts
from app.store import Store

NOW = 1_000_000.0
H = parse_hosts({"hosts": [{"id": "h1", "hostname": "web01", "updates_count": 3}]})[0]
H0 = parse_hosts({"hosts": [{"id": "h2", "hostname": "db01", "updates_count": 0}]})[0]


def ps(status, ago_h=0.0):
    return PatchState("h1", "web01", "r1", status, 1, NOW - ago_h * 3600)


def test_should_patch():
    assert should_patch(H, None, NOW, 24, False)
    assert not should_patch(H0, None, NOW, 24, False)
    assert not should_patch(H, None, NOW, 24, True)  # undantagen
    assert not should_patch(H, ps("running", 48), NOW, 24, False)  # pågår
    assert not should_patch(H, ps("completed", 1), NOW, 24, False)  # cooldown
    assert should_patch(H, ps("failed", 25), NOW, 24, False)


def test_store_patch_state(tmp_path):
    s = Store(str(tmp_path / "db"))
    s.set_patch("h1", "web01", "r1", "queued", 5)
    s.set_patch("h2", "db01", "r2", "completed", 6)
    assert [p.host_id for p in s.active_patches()] == ["h1"]
    s.set_patch_status("h1", "failed")
    assert s.active_patches() == [] and s.get_patch("h1").status == "failed"


def client(handler):
    c = PatchClient("http://pm", "bot", "pw")
    c._c = httpx.AsyncClient(base_url="http://pm/api/v1", transport=httpx.MockTransport(handler))
    return c


async def test_trigger_logs_in_and_relogs_on_401():
    calls = []
    logins = iter(["t1", "t2"])

    def handler(req):
        calls.append((req.method, req.url.path, req.headers.get("authorization")))
        if req.url.path == "/api/v1/auth/login":
            assert json.loads(req.content) == {"username": "bot", "password": "pw"}
            return httpx.Response(200, json={"token": next(logins)})
        if req.headers["authorization"] == "Bearer t1":
            return httpx.Response(401, json={"error": "expired"})
        body = json.loads(req.content)
        assert body == {"host_id": "h1", "patch_type": "patch_all", "schedule_override": "immediate"}
        return httpx.Response(200, json={"patch_run_id": "r1", "run_at": "2026-11-02T03:00:00Z"})

    d = await client(handler).trigger("h1", immediate=True)
    assert d["patch_run_id"] == "r1"
    assert [c[1] for c in calls] == ["/api/v1/auth/login", "/api/v1/patching/trigger",
                                      "/api/v1/auth/login", "/api/v1/patching/trigger"]


async def test_trigger_errors():
    def tfa(req):
        return httpx.Response(200, json={"requiresTfa": True})
    with pytest.raises(PatchAuthError):
        await client(tfa).trigger("h1", False)

    def conflict(req):
        if req.url.path.endswith("/login"):
            return httpx.Response(200, json={"token": "t"})
        assert "schedule_override" not in json.loads(req.content)
        return httpx.Response(409, json={"error": "active run"})
    with pytest.raises(PatchConflict):
        await client(conflict).trigger("h1", False)


async def test_trigger_refused_and_cooldown():
    from app.patching import PatchRefused

    def handler(req):
        if req.url.path.endswith("/login"):
            return httpx.Response(200, json={"token": "t"})
        return httpx.Response(400, json={"error": "Update the PatchMon agent on this host to v2.1.4"})
    with pytest.raises(PatchRefused, match="v2.1.4"):
        await client(handler).trigger("h1", False)
    assert not should_patch(H, ps("refused", 1), NOW, 24, False)
    assert should_patch(H, ps("refused", 25), NOW, 24, False)
