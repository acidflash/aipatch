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


SHELL_404 = """$ apt-get update -qq
$ apt-get -o Dpkg::Options::=--force-confdef --with-new-pkgs upgrade -y
Reading package lists...
2 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.
Err:1 http://security.ubuntu.com/ubuntu jammy-security/main amd64 libtiff5 amd64 4.3.0-6ubuntu0.14
  404  Not Found [IP: 91.189.91.82 80]
Get:2 http://archive.ubuntu.com/ubuntu jammy-updates/universe amd64 libdav1d5 amd64 0.9.2-1ubuntu0.1 [463 kB]
E: Failed to fetch http://security.ubuntu.com/ubuntu/pool/main/t/tiff/libtiff5_4.3.0-6ubuntu0.14_amd64.deb  404  Not Found
E: Unable to fetch some archives, maybe run apt-get update or try with --fix-missing?

[apt-get upgrade error] exit status 100

--- Patch run failed at 2026-11-26T10:26:09Z ---"""


def test_apt_errors():
    from app.patching import apt_errors
    out = apt_errors(SHELL_404)
    assert out.splitlines()[0].startswith("Err:1") and "404" in out and "Unable to fetch" in out
    assert "Reading package" not in out
    assert apt_errors("a\nb\n--- Patch run failed ---") == "a\nb"
    assert apt_errors(None) == "" and len(apt_errors("E: " + "x" * 2000)) == 700


def test_failed_is_retried_soon_then_cooldown():
    def failed(attempts, ago_min):
        return PatchState("h1", "web01", "r1", "failed", 1, NOW - ago_min * 60, attempts)
    assert not should_patch(H, failed(1, 30), NOW, 24, False, retry_min=60, retries=1)
    assert should_patch(H, failed(1, 61), NOW, 24, False, retry_min=60, retries=1)
    assert not should_patch(H, failed(2, 61), NOW, 24, False, retry_min=60, retries=1)  # omförsök slut
    assert should_patch(H, failed(2, 25 * 60), NOW, 24, False, retry_min=60, retries=1)
    assert not should_patch(H, failed(1, 61), NOW, 24, False, retry_min=60, retries=0)
    # bara "failed" försöks igen snart – inte timed_out/cancelled
    to = PatchState("h1", "web01", "r1", "timed_out", 1, NOW - 61 * 60, 1)
    assert not should_patch(H, to, NOW, 24, False, retry_min=60, retries=1)


def test_store_migrates_attempts(tmp_path):
    import sqlite3
    db = str(tmp_path / "db")
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE patch_state(host_id TEXT PRIMARY KEY, name TEXT, run_id TEXT, "
              "status TEXT NOT NULL, message_id INTEGER, triggered_at REAL)")
    c.execute("INSERT INTO patch_state VALUES('h1','web01','r1','failed',5,1.0)")
    c.commit()
    c.close()
    s = Store(db)
    assert s.get_patch("h1").attempts == 1
    s.set_patch("h1", "web01", "r2", "queued", 6, attempts=2)
    assert s.get_patch("h1").attempts == 2


async def test_failed_run_shows_apt_errors_and_retries(tmp_path, monkeypatch):
    from tests.test_poll import make_bot
    bot = make_bot(tmp_path)
    bot.cfg = bot.cfg.__class__(**{**bot.cfg.__dict__, "dry_run": False, "auto_patch": True})
    edits, sent = [], []

    async def edit(mid, text, color):
        edits.append(text)
    bot.edit_message = edit

    class FakePatcher:
        async def run(self, run_id):
            return {"status": "failed", "error_message": "apt-get upgrade failed: exit status 100",
                    "shell_output": SHELL_404}

        async def trigger(self, host_id, immediate):
            return {"patch_run_id": "r2"}
    bot.patcher = FakePatcher()

    class Ch:
        async def send(self, embed):
            sent.append(embed.title)
            return type("M", (), {"id": 77})()

    async def channel():
        return Ch()
    bot.channel = channel

    bot.store.set_patch("h1", "web01", "r1", "running", 5, triggered_at=NOW)
    await bot.check_patch_runs()
    assert "404" in edits[0] and "Försöker igen" in edits[0] and edits[0].rstrip().count("```") == 2
    ps = bot.store.get_patch("h1")
    assert ps.status == "failed" and ps.attempts == 1
    assert ps.triggered_at > NOW  # väntan räknas från misslyckandet, inte från start

    # efter retry_min triggas ett nytt försök (försök 2)
    assert not should_patch(H, ps, ps.triggered_at + 1800, 24, False, 60, 1)
    assert should_patch(H, ps, ps.triggered_at + 3601, 24, False, 60, 1)
    await bot.start_patch(H)
    ps = bot.store.get_patch("h1")
    assert ps.attempts == 2 and ps.status == "queued" and "försök 2" in sent[0]

    # misslyckas försök 2 blir det cooldown
    bot.store.set_patch_status("h1", "running")
    await bot.check_patch_runs()
    assert "Nästa försök" in edits[1] and "Försöker igen" not in edits[1]
    ps = bot.store.get_patch("h1")
    assert not should_patch(H, ps, ps.triggered_at + 7200, 24, False, 60, 1)


async def test_long_error_message_keeps_apt_and_retry(tmp_path):
    from tests.test_poll import make_bot
    bot = make_bot(tmp_path)
    edits = []

    async def edit(mid, text, color):
        edits.append(text)
    bot.edit_message = edit

    class P:
        async def run(self, run_id):
            return {"status": "failed", "error_message": "x" * 5000, "shell_output": "E: " + "y" * 5000}
    bot.patcher = P()
    bot.store.set_patch("h1", "web01", "r1", "running", 5)
    await bot.check_patch_runs()
    assert len(edits[0]) <= 1000 and edits[0].count("```") == 2 and "Försöker igen" in edits[0]
