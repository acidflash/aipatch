import logging

import anthropic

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
    def __init__(self, api_key: str, model: str):
        self.model = model
        self.client = anthropic.AsyncAnthropic(api_key=api_key) if api_key else None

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
            resp = await self.client.messages.create(
                model=self.model,
                max_tokens=1024,
                system=SYSTEM,
                output_config={"effort": "low"},
                messages=[{"role": "user", "content": f"Serverdata: {data}"}],
            )
            if resp.stop_reason == "refusal":
                return fallback(host, system)
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            return text or fallback(host, system)
        except anthropic.APIError as e:
            log.warning("AI-sammanfattning misslyckades: %s", e)
            return fallback(host, system)
