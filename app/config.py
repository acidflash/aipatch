import os
from dataclasses import dataclass, field

import yaml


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
    patchmon_id: str | None = None


@dataclass(frozen=True)
class Config:
    patchmon_url: str
    patchmon_key: str
    patchmon_secret: str
    discord_token: str
    discord_channel_id: int
    approver_role: str
    anthropic_key: str
    ai_model: str
    poll_interval_min: float
    remind_hours: float
    post_reboot_grace_hours: float
    reboot_timeout_min: float
    dry_run: bool
    db_path: str
    ssh_key_path: str
    known_hosts_path: str
    targets: dict[str, SSHTarget] = field(default_factory=dict)


def load_targets(path: str) -> dict[str, SSHTarget]:
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    defaults = data.get("defaults") or {}
    out: dict[str, SSHTarget] = {}
    for name, h in (data.get("hosts") or {}).items():
        h = h or {}
        out[str(name).lower()] = SSHTarget(
            host=h.get("ssh_host", name),
            port=int(h.get("port", defaults.get("port", 22))),
            user=h.get("user", defaults.get("user", "aipatch")),
            patchmon_id=str(h["patchmon_id"]) if h.get("patchmon_id") else None,
        )
    return out


def load() -> Config:
    e = os.environ
    return Config(
        patchmon_url=e["PATCHMON_URL"].rstrip("/"),
        patchmon_key=e["PATCHMON_TOKEN_KEY"],
        patchmon_secret=e["PATCHMON_TOKEN_SECRET"],
        discord_token=e["DISCORD_TOKEN"],
        discord_channel_id=int(e["DISCORD_CHANNEL_ID"]),
        approver_role=e.get("DISCORD_APPROVER_ROLE", "patch-admin"),
        anthropic_key=e.get("ANTHROPIC_API_KEY", ""),
        ai_model=e.get("AI_MODEL", "claude-haiku-5-5"),
        poll_interval_min=float(e.get("POLL_INTERVAL_MIN", 15)),
        remind_hours=float(e.get("REMIND_HOURS", 24)),
        post_reboot_grace_hours=float(e.get("POST_REBOOT_GRACE_HOURS", 2)),
        reboot_timeout_min=float(e.get("REBOOT_TIMEOUT_MIN", 10)),
        dry_run=_bool(e.get("DRY_RUN"), True),
        db_path=e.get("DB_PATH", "/data/aipatch.db"),
        ssh_key_path=e.get("SSH_KEY_PATH", "/secrets/id_ed25519"),
        known_hosts_path=e.get("KNOWN_HOSTS_PATH", "/secrets/known_hosts"),
        targets=load_targets(e.get("HOSTS_FILE", "/config/hosts.yml")),
    )
