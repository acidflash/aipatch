from app.config import load_targets
from app.patchmon import parse_hosts


def test_parse_hosts():
    data = {"total": 2, "hosts": [
        {"id": "a-1", "friendly_name": "Web", "hostname": "web01", "ip": "10.0.0.1",
         "os_type": "Ubuntu", "os_version": "24.04", "needs_reboot": True,
         "updates_count": 5, "security_updates_count": 2},
        {"id": "b-2", "hostname": "db01", "ip": None},
    ]}
    a, b = parse_hosts(data)
    assert a.needs_reboot and a.security_updates_count == 2 and a.os == "Ubuntu 24.04"
    assert not b.needs_reboot and b.friendly_name == "db01" and b.ip == ""


def test_load_targets(tmp_path):
    p = tmp_path / "hosts.yml"
    p.write_text("defaults: {user: bot}\nhosts:\n  Web01: {ssh_host: 10.0.0.1}\n  db01: {port: 2222}\n")
    t = load_targets(str(p))
    assert t["web01"].host == "10.0.0.1" and t["web01"].user == "bot" and t["web01"].port == 22
    assert t["db01"].host == "db01" and t["db01"].port == 2222
