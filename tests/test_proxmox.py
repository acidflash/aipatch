import httpx
import pytest

from app.patchmon import Host
from app.proxmox import PDM, Guest, ProxmoxError, config_ips, find_guest, parse_resources, reboot

RES = [
    {"remote": "lab", "error": None, "resources": [
        {"type": "qemu", "id": "remote/lab/guest/101", "vmid": 101, "name": "teleport",
         "node": "pve1", "status": "running"},
        {"type": "lxc", "id": "remote/lab/guest/202", "vmid": 202, "name": "irc", "node": "pve2",
         "status": "running"},
        {"type": "qemu", "id": "remote/lab/guest/9000", "vmid": 9000, "name": "tpl", "template": 1},
        {"type": "node", "id": "remote/lab/node/pve1", "node": "pve1"},
    ]},
    {"remote": "dc2", "resources": [
        {"type": "qemu", "id": "remote/dc2/guest/300", "vmid": 300, "name": "dup"},
        {"type": "qemu", "id": "remote/dc2/guest/301", "vmid": 301, "name": "dup"},
    ]},
]


def H(hostname, friendly="", ip=""):
    return Host("id", hostname, friendly or hostname, ip, True, 0, 0, "")


def test_parse_resources():
    gs = parse_resources(RES)
    assert {(g.remote, g.vmid, g.type) for g in gs} == {
        ("lab", 101, "qemu"), ("lab", 202, "lxc"), ("dc2", 300, "qemu"), ("dc2", 301, "qemu")}
    # platt lista, remote ur id
    flat = parse_resources([{"type": "lxc", "id": "remote/x/guest/5", "name": "a"}])
    assert flat[0].remote == "x" and flat[0].vmid == 5


def test_parse_real_pdm_format():
    data = [
        {"remote": "pbs", "resources": [{"type": "pbs-node", "id": "remote/pbs/node/localhost", "name": "localhost"}]},
        {"remote": "PVE01", "resources": [
            {"type": "pve-qemu", "id": "remote/PVE01/guest/100", "vmid": 100, "name": "docker-vm-01",
             "node": "pve01", "status": "stopped", "template": False},
            {"type": "pve-lxc", "id": "remote/PVE01/guest/105", "vmid": 105, "name": "irc", "node": "pve01",
             "status": "running", "template": False},
            {"type": "pve-node", "id": "remote/PVE01/node/pve01", "name": "pve01"},
            {"type": "pve-storage", "id": "remote/PVE01/storage/pve01/local", "name": "local"},
        ]},
    ]
    gs = parse_resources(data)
    assert [(g.remote, g.vmid, g.type, g.name) for g in gs] == [
        ("PVE01", 100, "qemu", "docker-vm-01"), ("PVE01", 105, "lxc", "irc")]


def test_find_guest():
    gs = parse_resources(RES)
    assert find_guest(H("Teleport"), gs).vmid == 101
    assert find_guest(H("irc.example.lan"), gs).vmid == 202        # FQDN -> kortnamn
    assert find_guest(H("srv1", "irc"), gs).vmid == 202            # friendly_name
    assert find_guest(H("dup"), gs) is None                        # tvetydigt
    assert find_guest(H("okand"), gs) is None


def test_config_ips():
    assert config_ips({"ipconfig0": "ip=10.0.0.5/24,gw=10.0.0.1", "net0": "virtio=AA:BB,bridge=vmbr0"}) == {"10.0.0.5"}
    assert config_ips({"net0": "name=eth0,bridge=vmbr0,ip=192.168.1.9/24,gw=192.168.1.1"}) == {"192.168.1.9"}
    assert config_ips({"ipconfig0": "ip=dhcp", "net1": "name=eth1,ip=dhcp"}) == set()


class FakePDM:
    """Simulerar PDM: shutdown -> stopped, start -> running."""

    def __init__(self, cfg=None, status="running", start_fails=0):
        self.state, self.cfg, self.start_fails, self.calls = status, cfg or {}, start_fails, []

    def handler(self, req: httpx.Request):
        path = req.url.path
        self.calls.append((req.method, path))
        assert req.headers["Authorization"] == "PDMAPIToken=u@pdm!t:s"
        if path.endswith("/config"):
            if req.url.params.get("state") != "active":  # som riktiga PDM
                return httpx.Response(400, text="'state': parameter is missing and it is not optional")
            return httpx.Response(200, json={"data": self.cfg})
        if path.endswith("/status"):
            return httpx.Response(200, json={"data": {"status": self.state}})
        if path.endswith("/shutdown"):
            self.state = "stopped"
            return httpx.Response(200, json={"data": "UPID:x"})
        if path.endswith("/start"):
            if self.start_fails:
                self.start_fails -= 1
                return httpx.Response(500, json={"data": None})
            self.state = "running"
            return httpx.Response(200, json={"data": "UPID:y"})
        return httpx.Response(404)

    def client(self) -> PDM:
        p = PDM("https://pdm:8443", "u@pdm!t", "s")
        p._c = httpx.AsyncClient(base_url="https://pdm:8443/api2/json", headers=p._c.headers,
                                 transport=httpx.MockTransport(self.handler))
        return p


G = Guest("lab", 101, "qemu", "teleport", "pve1", "running")


async def test_reboot_full_cycle():
    f = FakePDM(cfg={"ipconfig0": "ip=10.0.0.5/24"})
    out = await reboot(f.client(), G, "10.0.0.5", 1, dry_run=False, poll=0)
    assert "Omstartad" in out and "IP verifierad" in out
    actions = [p.rsplit("/", 1)[1] for m, p in f.calls if m == "POST"]
    assert actions == ["shutdown", "start"]
    assert ("POST", "/api2/json/pve/remotes/lab/qemu/101/shutdown") in f.calls


async def test_reboot_dry_run_does_nothing():
    f = FakePDM()
    out = await reboot(f.client(), G, "10.0.0.5", 1, dry_run=True, poll=0)
    assert out.startswith("DRY_RUN") and "DHCP" in out
    assert not [c for c in f.calls if c[0] == "POST"]


async def test_reboot_refuses_ip_mismatch_and_stopped():
    with pytest.raises(ProxmoxError, match="IP stämmer inte"):
        await reboot(FakePDM(cfg={"ipconfig0": "ip=10.9.9.9/24"}).client(), G, "10.0.0.5", 1, False, 0)
    with pytest.raises(ProxmoxError, match="inte igång"):
        await reboot(FakePDM(status="stopped").client(), G, "10.0.0.5", 1, False, 0)


async def test_reboot_retries_start():
    f = FakePDM(start_fails=2)
    assert "Omstartad" in await reboot(f.client(), G, "", 1, False, 0)
    with pytest.raises(ProxmoxError, match="AVSTÄNGD"):
        await reboot(FakePDM(start_fails=5).client(), G, "", 1, False, 0)


def test_remote_errors():
    from app.proxmox import remote_errors
    assert remote_errors(RES) == []
    assert remote_errors([{"remote": "dc3", "error": "timeout", "resources": []}] + RES) == ["dc3"]


async def test_slow_shutdown_still_started():
    """Shutdown som inte hinner inom timeout men stoppar under uppföljningen startas igen."""
    f = FakePDM()
    orig = f.handler
    polls = {"n": 0}

    def slow(req):
        if req.url.path.endswith("/shutdown"):
            f.calls.append((req.method, req.url.path))
            return httpx.Response(200, json={"data": "UPID:x"})  # stannar inte direkt
        if req.url.path.endswith("/status") and f.state == "running" and any(
                p.endswith("/shutdown") for _, p in f.calls) and not any(p.endswith("/start") for _, p in f.calls):
            polls["n"] += 1
            if polls["n"] > 3:
                f.state = "stopped"
        return orig(req)
    f.handler = slow
    out = await reboot(f.client(), G, "", 0, False, 0)   # timeout 0 -> uppföljningen tar över
    assert "Omstartad" in out


async def test_shutdown_permission_denied_fails_fast():
    f = FakePDM()
    orig = f.handler

    def deny(req):
        if req.url.path.endswith("/shutdown"):
            f.calls.append((req.method, req.url.path))
            return httpx.Response(400, text="api error (status = 403: Permission check failed (/vms/122, VM.PowerMgmt)")
        return orig(req)
    f.handler = deny
    with pytest.raises(ProxmoxError, match="VM.PowerMgmt"):
        await reboot(f.client(), G, "", 10, False, 0)   # skulle annars vänta 10+5 min
    assert not any(p.endswith("/start") for _, p in f.calls)


def test_find_guest_manual_link_wins_over_name():
    from app.patchmon import Host
    from app.proxmox import Guest, find_guest
    h = Host("1", "web01.lan", "web01", "", True, 0, 0, "")
    by_name = Guest("pve1", 100, "qemu", "web01", "n", "running")
    other = Guest("pve2", 205, "lxc", "ubuntu-gammal", "n", "running")
    guests = [by_name, other]
    assert find_guest(h, guests) == by_name
    assert find_guest(h, guests, ("pve2", 205)) == other
    assert find_guest(h, guests, ("pve2", 999)) is None  # ingen fallback till namn
