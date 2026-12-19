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
    raise ValueError(f"Invalid boolean value: {v!r}")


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
    exclude_hosts: frozenset[str]
    poll_interval_min: float
    remind_hours: float
    post_reboot_grace_hours: float
    reboot_timeout_min: float
    dry_run: bool
    db_path: str
    auto_patch: bool = False
    patchmon_username: str = ""
    patchmon_password: str = ""
    auto_patch_immediate: bool = False
    auto_patch_cooldown_hours: float = 24
    auto_patch_exclude: frozenset[str] = frozenset()
    cleanup_messages: bool = True
    auto_patch_retry_min: float = 60
    auto_patch_retries: int = 1
    poll_alert_min: float = 60




def exclude_set(raw: str, pdm_url: str, pdm_hostname: str) -> frozenset[str]:
    """Never shut down hosts in EXCLUDE_HOSTS or PDM itself (it cannot restart itself)."""
    from urllib.parse import urlparse
    names = {n.strip().lower() for n in raw.split(",") if n.strip()}
    for h in (urlparse(pdm_url).hostname or "", pdm_hostname):
        if h and not h.replace(".", "").isdigit():
            names.add(h.lower())
            names.add(h.split(".")[0].lower())
    return frozenset(names)


def load() -> Config:
    e = os.environ
    auto_patch = _bool(e.get("AUTO_PATCH"), False)
    if auto_patch and not (e.get("PATCHMON_USERNAME") and e.get("PATCHMON_PASSWORD")):
        raise ValueError("AUTO_PATCH=true requires PATCHMON_USERNAME and PATCHMON_PASSWORD")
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
        # PDM_CA_FILE (path inside the container) takes precedence over PDM_VERIFY_TLS
        pdm_verify=e.get("PDM_CA_FILE") or _bool(e.get("PDM_VERIFY_TLS"), True),
        exclude_hosts=exclude_set(e.get("EXCLUDE_HOSTS", ""), e["PDM_URL"], e.get("PDM_HOSTNAME", "")),
        poll_interval_min=float(e.get("POLL_INTERVAL_MIN", 15)),
        remind_hours=float(e.get("REMIND_HOURS", 24)),
        post_reboot_grace_hours=float(e.get("POST_REBOOT_GRACE_HOURS", 2)),
        reboot_timeout_min=float(e.get("REBOOT_TIMEOUT_MIN", 10)),
        dry_run=_bool(e.get("DRY_RUN"), True),
        db_path=e.get("DB_PATH", "/data/aipatch.db"),
        auto_patch=auto_patch,
        patchmon_username=e.get("PATCHMON_USERNAME", ""),
        patchmon_password=e.get("PATCHMON_PASSWORD", ""),
        auto_patch_immediate=_bool(e.get("AUTO_PATCH_IMMEDIATE"), False),
        auto_patch_cooldown_hours=float(e.get("AUTO_PATCH_COOLDOWN_HOURS", 24)),
        cleanup_messages=_bool(e.get("CLEANUP_MESSAGES"), True),
        auto_patch_retry_min=float(e.get("AUTO_PATCH_RETRY_MIN", 60)),
        auto_patch_retries=int(e.get("AUTO_PATCH_RETRIES", 1)),
        poll_alert_min=float(e.get("POLL_ALERT_MIN", 60)),
        auto_patch_exclude=frozenset(n.strip().lower() for n in e.get("AUTO_PATCH_EXCLUDE", "").split(",")
                                     if n.strip()),
    )
