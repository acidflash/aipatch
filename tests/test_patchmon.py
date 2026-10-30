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
