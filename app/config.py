import os
from dataclasses import dataclass


def _bool(v: str | None, default: bool) -> bool:
    if v is None or v.strip() == "":
        return default
    s = v.strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Ogiltigt booleskt värde: {v!r}")


@dataclass(frozen=True)
class Config:
    patchmon_url: str
    patchmon_key: str
    patchmon_secret: str
    discord_token: str
    discord_channel_id: int
    ollama_url: str
    ollama_model: str
    pdm_url: str
    pdm_token_id: str
    pdm_token_secret: str
    pdm_verify: bool | str
    poll_interval_min: float
    remind_hours: float
    post_reboot_grace_hours: float
    reboot_timeout_min: float
    dry_run: bool
    db_path: str




def load() -> Config:
    e = os.environ
    return Config(
        patchmon_url=e["PATCHMON_URL"].rstrip("/"),
        patchmon_key=e["PATCHMON_TOKEN_KEY"],
        patchmon_secret=e["PATCHMON_TOKEN_SECRET"],
        discord_token=e["DISCORD_TOKEN"],
        discord_channel_id=int(e["DISCORD_CHANNEL_ID"]),
        ollama_url=e.get("OLLAMA_URL", ""),
        ollama_model=e.get("OLLAMA_MODEL", "gemma4:12b-it-qat"),
        pdm_url=e["PDM_URL"],
        pdm_token_id=e["PDM_TOKEN_ID"],
        pdm_token_secret=e["PDM_TOKEN_SECRET"],
        # PDM_CA_FILE (sökväg i containern) vinner över PDM_VERIFY_TLS
        pdm_verify=e.get("PDM_CA_FILE") or _bool(e.get("PDM_VERIFY_TLS"), True),
        poll_interval_min=float(e.get("POLL_INTERVAL_MIN", 15)),
        remind_hours=float(e.get("REMIND_HOURS", 24)),
        post_reboot_grace_hours=float(e.get("POST_REBOOT_GRACE_HOURS", 2)),
        reboot_timeout_min=float(e.get("REBOOT_TIMEOUT_MIN", 10)),
        dry_run=_bool(e.get("DRY_RUN"), True),
        db_path=e.get("DB_PATH", "/data/aipatch.db"),
    )
