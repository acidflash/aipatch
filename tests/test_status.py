from app.discord_ui import host_embed, overview_embed
from app.patching import PatchState
from app.patchmon import Host
from app.store import HostState, Store


def host(name, reboot=False, upd=0, sec=0):
    return Host(name, f"{name}.lan", name, "10.0.0.1", reboot, upd, sec, "debian 12")


def fields(e):
    return {f.name: f.value for f in e.fields}


def test_overview_counts_and_states():
    hosts = [host("a", True, 3, 1), host("b", upd=2), host("c")]
    states = [HostState("a", "a", "pending", 1, None), HostState("d", "d", "declined", 2, 1_700_000_000)]
    patches = [PatchState("b", "b", "r1", "running", 3, 1_700_000_000)]
    e = overview_embed(hosts=hosts, guests=5, remote_errors=["pve2"], states=states, patches=patches,
                       last_poll=1_700_000_000, last_error="", next_poll=None, dry_run=True, auto_patch=False)
    f = fields(e)
    assert "3 hosts" in f["PatchMon"] and "1 behöver omstart" in f["PatchMon"]
    assert "2 har uppdateringar (1 säkerhet)" in f["PatchMon"]
    assert "pve2" in f["PDM"]
    assert f["⏳ Väntar på svar (1)"] == "a"
    assert "påminner <t:1700000000:f>" in f["❌ Nekad (1)"]
    assert "b (running)" in f["🩹 Patchning pågår (1)"]
    assert "DRY_RUN=på" in e.description


def test_overview_idle_and_error():
    e = overview_embed(hosts=[], guests=0, remote_errors=[], states=[], patches=[], last_poll=None,
                       last_error="", next_poll=None, dry_run=False, auto_patch=True)
    assert "Läge" in fields(e) and "aldrig" in e.description
    e = overview_embed(hosts=[], guests=0, remote_errors=[], states=[], patches=[], last_poll=1.0,
                       last_error="ConnectError: boom", next_poll=None, dry_run=False, auto_patch=True)
    assert "boom" in fields(e)["⚠️ Senaste poll misslyckades"]


def test_host_embed_with_history(tmp_path):
    s = Store(str(tmp_path / "db"))
    s.log("a", "a", "asked")
    s.log("a", "a", "declined", "jonas")
    s.upsert("a", "a", "declined", 1, 1_700_000_000)
    e = host_embed(host("a", True), s.get("a"), None, None, False, s.events("a"))
    f = fields(e)
    assert f["Behöver omstart"] == "Ja"
    assert "Ingen unik" in f["Proxmox"]
    assert f["Historik"].splitlines()[0].endswith("declined (jonas)")
    assert "❌ Nekad" in f["Omstart"]


def test_overview_stays_under_discord_limit():
    states = [HostState(str(i), "x" * 60 + str(i), st, i, 1_700_000_000)
              for i, st in enumerate(["pending", "declined", "rebooting", "rebooted", "unmanaged"] * 40)]
    patches = [PatchState(str(i), "y" * 60, "r", "running", i, 1.0) for i in range(40)]
    e = overview_embed(hosts=[host("a")], guests=1, remote_errors=["r" * 500], states=states, patches=patches,
                       last_poll=1.0, last_error="e" * 2000, next_poll=2.0, dry_run=True, auto_patch=True)
    assert len(e) < 6000 and len(e.fields) <= 25


def test_reboots_embed():
    from app.discord_ui import reboots_embed
    from app.proxmox import Guest
    g = Guest("pve1", 101, "qemu", "b", "n1", "running")
    rows = [(host("b", True), HostState("b", "b", "declined", 1, 1_700_000_000), g, False),
            (host("a", True), None, None, False),
            (host("c", True), None, None, True)]
    e = reboots_embed(rows, 1_700_000_000)
    assert e.title == "🔁 Behöver omstart (3)"
    d = e.description
    assert d.index("**a**") < d.index("**b**") < d.index("**c**")
    assert "Ej frågad än" in d and "manuellt" in d
    assert "❌ Nekad – <t:1700000000:f>" in d and "VM 101" in d
    assert "undantagen" in d


def test_reboots_embed_empty_and_many():
    from app.discord_ui import reboots_embed
    assert "Ingen host" in reboots_embed([], 1.0).description
    assert "Ingen poll" in reboots_embed([], None).description
    many = [(host(f"h{i:03}" + "x" * 50, True), None, None, False) for i in range(200)]
    e = reboots_embed(many, 1.0)
    assert len(e.description) <= 4096 and "till" in e.description
