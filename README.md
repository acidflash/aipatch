# aipatch

Discord-bot som läser PatchMon, frågar om omstart (Approve/Decline) när en burk har `needs_reboot`,
startar om via Proxmox Datacenter Manager (PDM) vid Approve och påminner igen efter `REMIND_HOURS` vid Decline.
En lokal LLM via Ollama skriver en kort motivering/riskbedömning i frågan.
Ingen SSH behövs – boten pratar bara med PatchMon, PDM, Discord och Ollama.

**Automatisk patchning (valfritt, `AUTO_PATCH=true`):** hosts med väntande uppdateringar patchas
via PatchMons egen patch-funktion (*Patch All*). Boten startar körningen, PatchMons patch-policy
bestämmer när den körs, och Discord får ett meddelande som uppdateras när den är klar eller felar.
Behöver hosten startas om efteråt tar det vanliga Approve/Decline-flödet över.
Misslyckas körningen visas apt:s felrader (`E:`/`Err:` ur PatchMons utskrift) i meddelandet, och den
försöks igen efter `AUTO_PATCH_RETRY_MIN` (standard 60 min, `AUTO_PATCH_RETRIES` gånger) – vanligt vid
tillfälliga fel som 404 från en spegel mitt i synk eller dpkg-låset upptaget av unattended-upgrades.

**Poll nere:** Når boten inte PatchMon/PDM loggas nätverksfel som en rad (ingen traceback). Har poll
misslyckats i `POLL_ALERT_MIN` minuter (standard 60, 0 = av) skickas en varning i kanalen, som ändras
till "fungerar igen" vid nästa lyckade poll. `/status` visar senaste felet.

**Koppling host → gäst:** PatchMon-hostens `hostname` (även kortnamn av FQDN) eller `friendly_name`
matchas mot VM/LXC-namnet i PDM. Matchningen måste vara unik över alla remotes, annars ingen knapp.
Matchar namnen inte går hosten att koppla manuellt med `/link` (sparas i tabellen `host_link`).

**Omstart:** PDM har ingen reboot-endpoint, så det görs som `shutdown` (ACPI) → vänta `stopped` →
`start` → vänta `running`. Start försöks 3 gånger; misslyckas den larmar boten att gästen är avstängd.

**Säkerhetskontroller före omstart:** gästen måste vara `running`, och har den statisk IP i
Proxmox-config (`ipconfigN` för cloud-init, `netN` för LXC) måste den matcha PatchMons IP.
Med DHCP går IP:n inte att se via PDM – då gäller bara namnmatchningen.

## Kommandon
Skriv i bot-kanalen (svaret syns bara för dig):
- `/status` – översikt: senaste poll, DRY_RUN/AUTO_PATCH, antal hosts/omstarter/uppdateringar,
  PDM-remotes som inte svarar, väntande frågor, nekade (med påminnelsetid), pågående omstarter och patchningar.
- `/status host:<namn>` – detaljer för en host (autocomplete): uppdateringar, Proxmox-gäst, state och historik.
- `/reboots` – hosts som behöver startas om: var frågan står (väntar, nekad + påminnelse, startar om,
  ej frågad än) och vilken VM/LXC som startas om, eller om det måste göras manuellt.
- `/link host:<host> guest:<VM/LXC>` – koppla en host till rätt gäst när namnen inte matchar (båda med
  autocomplete). Kopplingen vinner över namnmatchning. `/unlink host:<host>` tar bort den.
  En gäst kan bara höra till en host. Väntar en fråga när kopplingen ändras ersätts den med en ny med rätt mål.
- `/reboot host:<host>` – skicka omstartsfrågan (Approve/Decline) igen direkt, även om den är nekad och
  påminnelsen ligger längre fram. Utan host: alla som behöver omstart, har en VM/LXC och saknar öppen fråga.
  Startar aldrig om själv – Approve krävs. `/link` skickar frågan direkt om hosten behöver omstart.
- `/cleanup` – raderar botens gamla meddelanden i kanalen som inte längre är aktuella (lösta hosts,
  ersatta frågor). Kvar blir öppna omstartsfrågor/statusar och senaste patch-meddelandet per host.
- `/poll` – läser PatchMon och PDM direkt i stället för att vänta på nästa intervall (frågor/patchningar
  skickas som vanligt). Nästa schemalagda poll räknas från den manuella. Krockar aldrig med en pågående poll.

Kommandona registreras i servern där `DISCORD_CHANNEL_ID` ligger när boten startar. Bot-inbjudningar
med scope `bot` ger rätt behörighet. Syns kommandona inte, bjud in boten igen med scopes
`bot` + `applications.commands`. Kommandona fungerar bara i bot-kanalen.

**Städning (`CLEANUP_MESSAGES=true`, standard):** när PatchMon slutar flagga en host raderas dess
meddelande, och när en påminnelse skickas raderas den gamla frågan. Kanalen visar då bara det som
återstår. Historiken finns kvar i tabellen `events`. `false` = meddelanden markeras ✅ i stället.

## Flöde
| State | Betyder |
|---|---|
| `pending` | Fråga skickad, väntar på knapp |
| `declined` | Nekad – ny fråga när påminnelsetiden passerat |
| `rebooting` | Omstart pågår (shutdown → start via PDM) |
| `rebooted` | Klar – om PatchMon fortfarande flaggar efter `POST_REBOOT_GRACE_HOURS` frågar den igen |
| `unmanaged` | Ingen unik VM/LXC i PDM med samma namn – bara info, ingen knapp |
| `resolved` | PatchMon flaggar inte längre |

Patchkörningar spåras i tabellen `patch_state`. Historik finns i tabellen `events` i `data/aipatch.db`.

## Setup

### 1. PatchMon-token
PatchMon → **Settings → Integrations → Auto-Enrollment & API** → ny token med scope `host:get`.
Spara key + secret (secret visas bara en gång) i `.env`.

### 1b. Auto-patch (valfritt)
Patch-API:t i PatchMon kräver inloggad användare – integrations-token räcker inte.
1. PatchMon → **Settings → Users** → ny användare, t.ex. `aipatch`, **utan 2FA**, med en roll som har
   *View Hosts* + *Manage Patching*.
2. PatchMon → **Patching → Policies**: välj när körningar ska ske (Immediate / Delayed / Fixed time,
   t.ex. 03:00) och tilldela hosts/grupper. Utan policy körs det direkt.
3. Sätt `AUTO_PATCH=true`, `PATCHMON_USERNAME`, `PATCHMON_PASSWORD` i `.env`. `AUTO_PATCH_EXCLUDE`
   för hosts som aldrig ska patchas automatiskt.

Med `DRY_RUN=true` postas bara "skulle patcha" i Discord.

### 2. Discord-bot
1. https://discord.com/developers/applications → **New Application** → **Bot** → **Reset Token** → `DISCORD_TOKEN`.
2. Inga privilegierade intents behövs.
3. **OAuth2 → URL Generator**: scope `bot`, rättigheter *View Channel, Send Messages, Embed Links, Read Message History*. Öppna länken och bjud in boten.
4. Discord → Inställningar → Avancerat → **Utvecklarläge**. Högerklicka kanalen → *Kopiera kanal-ID* → `DISCORD_CHANNEL_ID`.
5. Alla som ser kanalen kan trycka Approve/Decline – håll kanalen privat.

### 3. Proxmox Datacenter Manager
1. PDM → **Access Control → API Token** → ny token, t.ex. `aipatch@pdm!bot`.
2. Ge token behörighet **Resource.Audit + Resource.Manage** på `/resource` (eller per remote).
   Tokens har inga rättigheter från början.
3. Fyll i `PDM_URL` (t.ex. `https://pdm.lan:8443`), `PDM_TOKEN_ID`, `PDM_TOKEN_SECRET` i `.env`.
4. Självsignerat cert: `echo | openssl s_client -connect <pdm>:8443 | openssl x509 > secrets/pdm-ca.pem`, sätt `PDM_CA_FILE=/secrets/pdm-ca.pem`.
   Certet gäller bara PDM:s namn – finns det inte i DNS, sätt `PDM_HOSTNAME` + `PDM_IP` så mappas det i containern
   (eller `PDM_VERIFY_TLS=false` om du accepterar risken).
5. Döp VM/LXC i Proxmox likadant som hosten i PatchMon.
6. Sätt `EXCLUDE_HOSTS` till burken boten kör på (om den är en gäst). PDM själv undantas automatiskt –
   en avstängd PDM eller bot kan inte starta sig igen.

Test av token:
```bash
curl -s -H "Authorization: PDMAPIToken=aipatch@pdm!bot:<secret>" https://pdm.lan:8443/api2/json/resources/list | head -c 300
```

### 4. Ollama
På Ollama-servern (t.ex. Mac mini): `ollama pull gemma4:12b-it-qat` och se till att den lyssnar på nätet –
macOS-appen: `launchctl setenv OLLAMA_HOST 0.0.0.0` och starta om Ollama. Testa från den här burken:
`curl http://<mac-ip>:11434/api/tags`. Sätt `OLLAMA_URL` och `OLLAMA_MODEL` i `.env`.

### 5. Starta
```bash
cp .env.example .env            # fyll i
mkdir -p data
echo "PUID=$(id -u)" >> .env && echo "PGID=$(id -g)" >> .env   # containern kör som du
docker compose up -d --build
docker compose logs -f
```
Börja med `DRY_RUN=true` (loggar in, läser boot_id, men startar inte om). Sätt `false` när allt ser rätt ut.

## Test
```bash
docker build --build-arg DEV=true -t aipatch:dev . && docker run --rm aipatch:dev python -m pytest -q
```
