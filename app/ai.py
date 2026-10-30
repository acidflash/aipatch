import logging

import httpx

from .patchmon import Host

log = logging.getLogger(__name__)

SYSTEM = (
    "Du är en driftassistent. Skriv på svenska, max 3 korta meningar, utan rubriker. "
    "Förklara varför servern behöver startas om och bedöm risken med att vänta "
    "(låg/medel/hög) utifrån datan. Hitta inte på fakta som inte finns i datan."
)


def fallback(host: Host, system: dict) -> str:
    reason = system.get("reboot_reason") or "PatchMon rapporterar att omstart krävs"
    return f"{reason}. {host.security_updates_count} säkerhetsuppdateringar väntar."


class Summarizer:
    """AI-sammanfattning via Ollama (/api/chat). Tom OLLAMA_URL = ingen AI."""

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
                "think": False,  # tänkande modeller (gemma4/qwen3) annars tomt svar inom num_predict
                "options": {"temperature": 0.3, "num_predict": 300},
                "messages": [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Serverdata: {data}"},
                ],
            })
            r.raise_for_status()
            msg = r.json().get("message")
            text = msg.get("content") if isinstance(msg, dict) else None
            return text.strip() if isinstance(text, str) and text.strip() else fallback(host, system)
        except (httpx.HTTPError, ValueError, AttributeError) as e:
            log.warning("AI-sammanfattning (Ollama) misslyckades: %s", e)
            return fallback(host, system)
