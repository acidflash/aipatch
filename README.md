# aipatch

Discord-bot som läser PatchMon, frågar om omstart (Approve/Decline) när en burk har `needs_reboot`,
startar om via SSH vid Approve och påminner igen efter `REMIND_HOURS` vid Decline.
En lokal LLM via Ollama skriver en kort motivering/riskbedömning i frågan.
Alla hosts i PatchMon kan startas om (efter Approve) – ingen egen hostlista. SSH går mot hostens IP
från PatchMon (annars hostname) och skyddas av strikt `known_hosts` samt kontroll att burkens
`/etc/machine-id` matchar PatchMons `machine_id` innan omstart.

## Flöde
| State | Betyder |
|---|---|
| `pending` | Fråga skickad, väntar på knapp |
| `declined` | Nekad – ny fråga när påminnelsetiden passerat |
| `rebooting` | Omstart pågår (väntar på nytt `boot_id`) |
| `rebooted` | Klar – om PatchMon fortfarande flaggar efter `POST_REBOOT_GRACE_HOURS` frågar den igen |
| `unmanaged` | PatchMon har ingen IP/hostname – bara info, ingen knapp |
| `resolved` | PatchMon flaggar inte längre |

Historik finns i tabellen `events` i `data/aipatch.db`.

## Setup

### 1. PatchMon-token
PatchMon → **Settings → Integrations → Auto-Enrollment & API** → ny token med scope `host:get`.
Spara key + secret (secret visas bara en gång) i `.env`.

### 2. Discord-bot
1. https://discord.com/developers/applications → **New Application** → **Bot** → **Reset Token** → `DISCORD_TOKEN`.
2. Inga privilegierade intents behövs.
3. **OAuth2 → URL Generator**: scope `bot`, rättigheter *View Channel, Send Messages, Embed Links, Read Message History*. Öppna länken och bjud in boten.
4. Discord → Inställningar → Avancerat → **Utvecklarläge**. Högerklicka kanalen → *Kopiera kanal-ID* → `DISCORD_CHANNEL_ID`.
5. Skapa rollen `patch-admin` (eller vad du sätter i `DISCORD_APPROVER_ROLE`) och ge den till de som får godkänna.

### 3. SSH
Styrs i `.env`:

| Variabel | Default | Betyder |
|---|---|---|
| `SSH_USER` | `aipatch` | Användare på burkarna |
| `SSH_PORT` | `22` | Port |
| `SSH_KEY` | `id_ed25519` | Privat nyckel – filnamn i `./secrets/` eller absolut sökväg i containern |
| `SSH_KEY_PASSPHRASE` | – | Lösenfras om nyckeln är skyddad |
| `KNOWN_HOSTS` | `known_hosts` | Fil i `./secrets/` |

Saknas nyckel eller known_hosts varnar boten vid start. Exempel med befintlig nyckel:
`cp ~/.ssh/id_ed25519 secrets/ && sudo chown 1000 secrets/id_ed25519 && chmod 600 secrets/id_ed25519`.

Ny nyckel:
```bash
mkdir -p secrets && ssh-keygen -t ed25519 -N '' -C aipatch -f secrets/id_ed25519
```
På varje burk:
```bash
sudo useradd -m -s /bin/bash aipatch
sudo install -d -m 700 -o aipatch -g aipatch /home/aipatch/.ssh
echo '<innehåll i secrets/id_ed25519.pub>' | sudo tee /home/aipatch/.ssh/authorized_keys
sudo chown aipatch: /home/aipatch/.ssh/authorized_keys && sudo chmod 600 /home/aipatch/.ssh/authorized_keys
echo 'aipatch ALL=(root) NOPASSWD: /usr/bin/systemctl reboot' | sudo tee /etc/sudoers.d/aipatch
sudo chmod 440 /etc/sudoers.d/aipatch && sudo visudo -c
```
Host keys – boten vägrar burkar som saknas i `secrets/known_hosts`. Hämta för alla PatchMon-hosts
(kör igen när nya hosts dykt upp i PatchMon; befintliga rader rörs inte):
```bash
docker compose run --rm -v ./secrets:/out -e KNOWN_HOSTS_OUT=/out/known_hosts aipatch python -m app.keyscan
```
Containern kör som uid 1000 – nyckeln måste vara läsbar för den: `chmod 600 secrets/id_ed25519 && sudo chown 1000 secrets/*`.

### 4. Ollama
På Ollama-servern (t.ex. Mac mini): `ollama pull gemma4:12b-it-qat` och se till att den lyssnar på nätet –
macOS-appen: `launchctl setenv OLLAMA_HOST 0.0.0.0` och starta om Ollama. Testa från den här burken:
`curl http://<mac-ip>:11434/api/tags`. Sätt `OLLAMA_URL` och `OLLAMA_MODEL` i `.env`.

### 5. Starta
```bash
cp .env.example .env            # fyll i
mkdir -p data secrets && sudo chown -R 1000:1000 data secrets   # containern kör som uid 1000
docker compose up -d --build
docker compose logs -f
```
Börja med `DRY_RUN=true` (loggar in, läser boot_id, men startar inte om). Sätt `false` när allt ser rätt ut.

## Test
```bash
docker build --build-arg DEV=true -t aipatch:dev . && docker run --rm aipatch:dev python -m pytest -q
```
