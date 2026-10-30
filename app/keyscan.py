"""Hämtar SSH-hostnycklar för alla PatchMon-hosts och lägger nya i known_hosts.

    docker compose run --rm aipatch python -m app.keyscan

Trust-on-first-use: kör när du vet att nätet är rent. Befintliga rader ändras inte,
så en burk som byter nyckel avvisas tills du själv tar bort raden.
"""
import asyncio
import os

import asyncssh

from . import config as cfgmod
from .logic import resolve_target
from .patchmon import PatchMon


def host_pattern(host: str, port: int) -> str:
    return host if port == 22 else f"[{host}]:{port}"


async def main():
    cfg = cfgmod.load()
    pm = PatchMon(cfg.patchmon_url, cfg.patchmon_key, cfg.patchmon_secret)
    hosts = await pm.hosts()
    await pm.close()

    path = os.environ.get("KNOWN_HOSTS_OUT", cfg.known_hosts_path)
    known = set()
    if os.path.exists(path):
        with open(path) as f:
            known = {line.split()[0] for line in f if line.strip() and not line.startswith("#")}

    added = 0
    with open(path, "a") as f:
        for h in hosts:
            t = resolve_target(h, cfg.ssh_user, cfg.ssh_port)
            if not t:
                print(f"- {h.friendly_name}: ingen adress")
                continue
            pat = host_pattern(t.host, t.port)
            if pat in known:
                print(f"= {h.friendly_name} ({pat}) finns redan")
                continue
            try:
                key = await asyncio.wait_for(asyncssh.get_server_host_key(t.host, t.port), 10)
            except (OSError, asyncssh.Error, asyncio.TimeoutError) as e:
                print(f"! {h.friendly_name} ({pat}): {type(e).__name__} {e}".rstrip())
                continue
            line = key.export_public_key("openssh").decode().split()
            f.write(f"{pat} {line[0]} {line[1]}\n")
            known.add(pat)
            added += 1
            print(f"+ {h.friendly_name} ({pat}) {line[0]}")
    print(f"{added} nya nycklar i {path}")


if __name__ == "__main__":
    asyncio.run(main())
