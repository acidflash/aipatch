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
class SSHTarget:
    host: str
    port: int
    user: str


@dataclass(frozen=True)
class Config:
    patchmon_url: str
    patchmon_key: str
    patchmon_secret: str
    discord_token: str
    discord_channel_id: int
    approver_role: str
    ollama_url: str
    ollama_model: str
    ssh_user: str
    ssh_port: int
    poll_interval_min: float
    remind_hours: float
    post_reboot_grace_hours: float
    reboot_timeout_min: float
    dry_run: bool
    db_path: str
    ssh_key_path: str
    known_hosts_path: str



def load() -> Config:
    e = os.environ
    return Config(
        patchmon_url=e["PATCHMON_URL"].rstrip("/"),
        patchmon_key=e["PATCHMON_TOKEN_KEY"],
        patchmon_secret=e["PATCHMON_TOKEN_SECRET"],
        discord_token=e["DISCORD_TOKEN"],
        discord_channel_id=int(e["DISCORD_CHANNEL_ID"]),
        approver_role=e.get("DISCORD_APPROVER_ROLE", "patch-admin"),
        ollama_url=e.get("OLLAMA_URL", ""),
        ollama_model=e.get("OLLAMA_MODEL", "gemma4:12b-it-qat"),
        ssh_user=e.get("SSH_USER", "aipatch"),
        ssh_port=int(e.get("SSH_PORT", 22)),
        poll_interval_min=float(e.get("POLL_INTERVAL_MIN", 15)),
        remind_hours=float(e.get("REMIND_HOURS", 24)),
        post_reboot_grace_hours=float(e.get("POST_REBOOT_GRACE_HOURS", 2)),
        reboot_timeout_min=float(e.get("REBOOT_TIMEOUT_MIN", 10)),
        dry_run=_bool(e.get("DRY_RUN"), True),
        db_path=e.get("DB_PATH", "/data/aipatch.db"),
        ssh_key_path=e.get("SSH_KEY_PATH", "/secrets/id_ed25519"),
        known_hosts_path=e.get("KNOWN_HOSTS_PATH", "/secrets/known_hosts"),
    )
