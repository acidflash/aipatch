import logging

import httpx

from .patchmon import Host

log = logging.getLogger(__name__)

SYSTEM = (
    "You are an operations assistant. Write in English in up to three short sentences, without headings. "
    "Explain why the server needs a reboot and rate the risk of waiting "
    "(low/medium/high). Use only the facts provided."
)


def fallback(host: Host, system: dict) -> str:
    reason = system.get("reboot_reason") or "PatchMon reports that a reboot is required"
    return f"{reason}. {host.security_updates_count} security updates pending."


class Summarizer:
    """Generate summaries via Ollama (/api/chat). Leave OLLAMA_URL empty to disable AI."""

    def __init__(self, url: str, model: str, timeout: float = 120):
        self.model = model
        self.client = httpx.AsyncClient(base_url=url.rstrip("/"), timeout=timeout) if url else None

    async def summarize(self, host: Host, system: dict) -> str:
        if not self.client:
            return fallback(host, system)
        data = {
            "host": host.friendly_name, "os": host.os,
            "updates": host.updates_count, "security_updates": host.security_updates_count,
            **{k: system.get(k) for k in (
                "reboot_reason", "kernel_version", "installed_kernel_version", "system_uptime")},
        }
        try:
            r = await self.client.post("/api/chat", json={
                "model": self.model,
                "stream": False,
                "think": False,  # reasoning models (gemma4/qwen3) may exhaust num_predict before answering
                "options": {"temperature": 0.3, "num_predict": 300},
                "messages": [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Server data: {data}"},
                ],
            })
            r.raise_for_status()
            msg = r.json().get("message")
            text = msg.get("content") if isinstance(msg, dict) else None
            return text.strip() if isinstance(text, str) and text.strip() else fallback(host, system)
        except (httpx.HTTPError, ValueError, AttributeError) as e:
            log.warning("AI summary (Ollama) failed: %s", e)
            return fallback(host, system)
