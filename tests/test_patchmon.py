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



def test_host_pattern():
    from app.keyscan import host_pattern
    assert host_pattern("10.0.0.1", 22) == "10.0.0.1"
    assert host_pattern("10.0.0.1", 2222) == "[10.0.0.1]:2222"


async def test_summarizer_ollama_and_fallback(monkeypatch):
    import httpx
    from app.ai import Summarizer
    h = parse_hosts({"hosts": [{"id": "a", "hostname": "web01", "needs_reboot": True,
                                "security_updates_count": 3}]})[0]

    def handler(req):
        assert req.url.path == "/api/chat"
        return httpx.Response(200, json={"message": {"role": "assistant", "content": " Ny kärna. "}})
    s = Summarizer("http://ollama:11434", "gemma3:12b")
    s.client = httpx.AsyncClient(base_url="http://ollama:11434", transport=httpx.MockTransport(handler))
    assert await s.summarize(h, {}) == "Ny kärna."

    s.client = httpx.AsyncClient(base_url="http://x", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert "3 säkerhetsuppdateringar" in await s.summarize(h, {"reboot_reason": "Kernel"})
    assert "3 säkerhetsuppdateringar" in await Summarizer("", "m").summarize(h, {})


async def test_reboot_refuses_wrong_machine(monkeypatch):
    import pytest
    from app import reboot as rb
    from app.config import SSHTarget

    async def fake_ids(*a):
        return ("boot1", "aaaa1111")
    monkeypatch.setattr(rb, "_ids", fake_ids)
    t = SSHTarget("10.0.0.1", 22, "aipatch")
    with pytest.raises(rb.RebootError, match="Fel burk"):
        await rb.reboot(t, "k", "kh", 1, True, "bbbb2222")
    with pytest.raises(rb.RebootError, match="saknar machine_id"):
        await rb.reboot(t, "k", "kh", 1, True, "")
    assert "DRY_RUN" in await rb.reboot(t, "k", "kh", 1, True, "AAAA-1111")
