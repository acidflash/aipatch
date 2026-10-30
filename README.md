# aipatch

Discord-bot som läser PatchMon, frågar om omstart (Approve/Decline) när en burk har `needs_reboot`,
startar om via SSH vid Approve och påminner igen efter `REMIND_HOURS` vid Decline.
Claude skriver en kort motivering/riskbedömning i frågan.

## Flöde
| State | Betyder |
|---|---|
| `pending` | Fråga skickad, väntar på knapp |
| `declined` | Nekad – ny fråga när påminnelsetiden passerat |
| `rebooting` | Omstart pågår (väntar på nytt `boot_id`) |
| `rebooted` | Klar – om PatchMon fortfarande flaggar efter `POST_REBOOT_GRACE_HOURS` frågar den igen |
| `unmanaged` | Saknas i `hosts.yml` – bara info, ingen knapp |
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
Host keys (boten vägrar okända hosts):
```bash
ssh-keyscan -p 22 10.0.0.11 >> secrets/known_hosts
```
Containern kör som uid 1000 – nyckeln måste vara läsbar för den: `chmod 600 secrets/id_ed25519 && sudo chown 1000 secrets/*`.

### 4. Starta
```bash
cp .env.example .env            # fyll i
cp hosts.example.yml hosts.yml  # allowlist
docker compose up -d --build
docker compose logs -f
```
Börja med `DRY_RUN=true` (loggar in, läser boot_id, men startar inte om). Sätt `false` när allt ser rätt ut.

## Test
```bash
docker build --build-arg DEV=true -t aipatch:dev . && docker run --rm aipatch:dev python -m pytest -q
```
