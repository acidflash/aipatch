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
    ssh_key_passphrase: str | None
    known_hosts_path: str



def secret_path(v: str) -> str:
    """Filnamn i ./secrets (monteras på /secrets) eller absolut sökväg i containern."""
    return v if os.path.isabs(v) else os.path.join("/secrets", v)


def check_ssh(cfg: "Config") -> list[str]:
    problems = []
    for label, path in (("SSH-nyckel", cfg.ssh_key_path), ("known_hosts", cfg.known_hosts_path)):
        if not os.path.isfile(path):
            problems.append(f"{label} saknas: {path}")
        elif not os.access(path, os.R_OK):
            problems.append(f"{label} är inte läsbar för uid {os.getuid()}: {path}")
    return problems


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
        ssh_key_path=secret_path(e.get("SSH_KEY") or e.get("SSH_KEY_PATH") or "id_ed25519"),
        ssh_key_passphrase=e.get("SSH_KEY_PASSPHRASE") or None,
        known_hosts_path=secret_path(e.get("KNOWN_HOSTS") or e.get("KNOWN_HOSTS_PATH") or "known_hosts"),
    )
