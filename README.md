# aipatch

This Discord bot checks PatchMon and asks you to Approve or Decline a reboot when a host has `needs_reboot`.
Approve reboots the host via Proxmox Datacenter Manager (PDM). Decline schedules a reminder after `REMIND_HOURS`.
A local LLM running through Ollama adds a brief explanation and risk assessment to the request.
No SSH is required – the bot only talks to PatchMon, PDM, Discord and Ollama.

**Automatic patching (optional, `AUTO_PATCH=true`)** uses PatchMon’s *Patch All* feature for hosts with pending updates.
The bot submits the job, PatchMon’s patch policy determines when it runs, and the bot posts a Discord
message that it updates when the job succeeds or fails. If the host needs a reboot afterward, the usual
Approve/Decline process takes over.
If a job fails, the message shows apt errors (`E:`/`Err:` lines from PatchMon’s output). The bot retries
after `AUTO_PATCH_RETRY_MIN` (default 60 minutes), up to `AUTO_PATCH_RETRIES` times. This helps with
temporary errors such as a 404 during a mirror sync or unattended-upgrades holding the dpkg lock.

**Polling failures** – If the bot cannot reach PatchMon or PDM, it logs each network error on one line
without a traceback. After `POLL_ALERT_MIN` minutes of consecutive failures (default 60, 0 = off), it posts
a channel alert and marks it as resolved on the next successful poll. `/status` shows the latest error.

**Host → guest mapping** – The bot matches the PatchMon host’s `hostname` (including the short form of an FQDN)
or `friendly_name` against VM/LXC names in PDM. Buttons appear only for a unique match across all remotes.
If the names differ, link the host manually with `/link` (stored in the `host_link` table).

**Reboots** – PDM has no reboot endpoint, so the bot runs `shutdown` (ACPI) → waits for `stopped` →
runs `start` → waits for `running`. If all 3 start attempts fail, the bot warns that the guest is off.

**Pre-reboot checks** – The guest must be `running`. Any static IP in the Proxmox configuration
(`ipconfigN` for cloud-init, `netN` for LXC) must match the IP in PatchMon.
With DHCP, PDM cannot show the IP, so the bot relies on the name match alone.

## Commands
Run these in the bot channel. Only you can see the reply.
- `/status` – Show the last poll, DRY_RUN/AUTO_PATCH, host/reboot/update counts, unresponsive PDM remotes,
  pending requests, declined requests with reminder times, and reboots and patch jobs in progress.
- `/status host:<name>` – Show updates, Proxmox guest, state and history for one host (autocomplete).
- `/reboots` – List hosts that need a reboot, each request’s status (pending, declined with reminder,
  rebooting or no request yet), and the target VM/LXC or whether a manual reboot is required.
- `/link host:<host> guest:<VM/LXC>` – Link a host to a guest when names differ (both support autocomplete).
  This overrides name matching. `/unlink host:<host>` removes the link. A guest can belong to only one host.
  Changing the link replaces any pending request with one targeting the correct guest.
- `/reboot host:<host>` – Resend the reboot request (Approve/Decline) immediately, even after a decline
  with a reminder scheduled for later. Omit the host to ask about all hosts that need a reboot, have a VM/LXC
  and have no open request. Reboots always require approval. `/link` asks immediately if a reboot is needed.
- `/cleanup` – Delete outdated bot messages (resolved hosts and superseded requests). Keep open reboot
  requests and statuses and the latest patch message for each host.
- `/poll` – Check PatchMon and PDM immediately, sending requests and starting patch jobs as usual.
  The next interval starts from the manual poll. Polls never overlap.

At startup, the bot registers commands on the server containing `DISCORD_CHANNEL_ID`. Inviting the bot
with the `bot` scope grants the required permissions. If commands are missing, invite it again with
`bot` + `applications.commands`. Commands only work in the bot channel.

**Cleanup (`CLEANUP_MESSAGES=true`, default)** – The bot deletes a host’s message when PatchMon stops
flagging it and removes the old request when sending a reminder. Only outstanding items remain in the
channel. The `events` table keeps the history. Set `false` to mark messages with ✅ instead.

## Workflow
| State | Meaning |
|---|---|
| `pending` | Request sent, waiting for a button click |
| `declined` | Declined – the bot asks again when the reminder is due |
| `rebooting` | Reboot in progress (shutdown → start via PDM) |
| `rebooted` | Complete – the bot asks again if PatchMon still flags the host after `POST_REBOOT_GRACE_HOURS` |
| `unmanaged` | No unique VM/LXC name match in PDM – information only, no buttons |
| `resolved` | PatchMon no longer flags the host |

The `patch_state` table tracks patch jobs. The `events` table in `data/aipatch.db` stores the history.

## Prerequisites
- **A Linux host with Docker Engine and the Docker Compose plugin** (`docker compose`). The bot runs as a
  single small container; no other local dependencies are needed. Python 3.12 is only needed to run the
  tests outside Docker.
- **[PatchMon](https://github.com/PatchMon/PatchMon)** with agents installed on the hosts to monitor, and an
  integration API token with the `host:get` scope. For auto-patching: a PatchMon user account without 2FA
  with *View Hosts* + *Manage Patching*.
- **Proxmox Datacenter Manager (PDM)** with your
  Proxmox VE remotes added, and an API token with **Resource.Audit + Resource.Manage** on `/resource`.
  The hosts must run as VMs or LXC containers on those remotes – bare-metal hosts are reported but cannot be rebooted.
- **A Discord server** where you can add a bot, and a private channel for it.
- **Ollama (optional)** with a model pulled (default `gemma4:12b-it-qat`) for AI summaries. Without it the
  bot still works; requests just lack the summary.
- **Network access** from the Docker host to PatchMon, PDM (port 8443), Ollama (port 11434) and outbound
  HTTPS to Discord. No inbound ports and no SSH to the hosts are required.

## Installation

### Quick start
```bash
git clone https://github.com/acidflash/aipatch.git
cd aipatch
cp .env.example .env && chmod 600 .env   # fill in the values from steps 1–4 below
mkdir -p data secrets
sed -i "s/^PUID=.*/PUID=$(id -u)/; s/^PGID=.*/PGID=$(id -g)/" .env   # run the container as your user
docker compose up -d --build
docker compose logs -f
```
Keep `DRY_RUN=true` (the default) for the first run. The log should show `Started.` followed by
`N hosts in PatchMon, M guests in PDM`, and the slash commands should appear in Discord. When the
requests in the channel look right, set `DRY_RUN=false` and run `docker compose up -d`.

**Updating:** `git pull && docker compose up -d --build`. The database in `./data` is kept; back up
`data/aipatch.db` first if you want to be able to roll back.

The steps below explain where each value in `.env` comes from.

### 1. PatchMon token
PatchMon → **Settings → Integrations → Auto-Enrollment & API** → create a token with the `host:get` scope.
Save the key and secret in `.env`. The secret appears only once.

### 1b. Auto-patch (optional)
PatchMon’s patch API requires a signed-in user. An integration token alone is insufficient.
1. PatchMon → **Settings → Users** → create a user such as `aipatch`, **without 2FA**, with a role granting
   *View Hosts* + *Manage Patching*.
2. PatchMon → **Patching → Policies** → choose a schedule (Immediate / Delayed / Fixed time,
   e.g. 03:00) and assign hosts/groups. Jobs run immediately without a policy.
3. Set `AUTO_PATCH=true`, `PATCHMON_USERNAME` and `PATCHMON_PASSWORD` in `.env`. Use `AUTO_PATCH_EXCLUDE`
   for hosts that should never be patched automatically.

With `DRY_RUN=true`, the bot only posts what it would patch in Discord.

### 2. Discord bot
1. https://discord.com/developers/applications → **New Application** → **Bot** → **Reset Token** → `DISCORD_TOKEN`.
2. No privileged intents are required.
3. **OAuth2 → URL Generator** → select the `bot` scope and *View Channel, Send Messages, Embed Links, Read Message History* permissions. Open the link and invite the bot.
4. Discord → Settings → Advanced → **Developer Mode**. Right-click the channel → *Copy Channel ID* → `DISCORD_CHANNEL_ID`.
5. Anyone who can see the channel can click Approve/Decline – keep it private.

### 3. Proxmox Datacenter Manager
1. PDM → **Access Control → API Token** → create a token such as `aipatch@pdm!bot`.
2. Grant the token **Resource.Audit + Resource.Manage** on `/resource` (or per remote).
   Tokens have no permissions by default.
3. Set `PDM_URL` (e.g. `https://pdm.lan:8443`), `PDM_TOKEN_ID` and `PDM_TOKEN_SECRET` in `.env`.
4. For a self-signed certificate, run `echo | openssl s_client -connect <pdm>:8443 | openssl x509 > secrets/pdm-ca.pem` and set `PDM_CA_FILE=/secrets/pdm-ca.pem`.
   The certificate only covers the PDM hostname. If DNS cannot resolve it, set `PDM_HOSTNAME` + `PDM_IP` to map it inside the container
   (or set `PDM_VERIFY_TLS=false` if you accept the risk).
5. Give the Proxmox VM/LXC the same name as the PatchMon host.
6. Add the bot host to `EXCLUDE_HOSTS` if it is a guest. The bot automatically excludes PDM –
   neither PDM nor the bot can start itself after shutting down.

Test the token
```bash
curl -s -H "Authorization: PDMAPIToken=aipatch@pdm!bot:<secret>" https://pdm.lan:8443/api2/json/resources/list | head -c 300
```

### 4. Ollama
On the Ollama server (e.g. a Mac mini), run `ollama pull gemma4:12b-it-qat` and enable network access.
For the macOS app, run `launchctl setenv OLLAMA_HOST 0.0.0.0` and restart Ollama. Test from the bot host
with `curl http://<mac-ip>:11434/api/tags`. Set `OLLAMA_URL` and `OLLAMA_MODEL` in `.env`.

### 5. Start the bot
Run the commands in [Quick start](#quick-start). Start with `DRY_RUN=true` (the bot reads PatchMon and PDM and
posts requests, but logs "would reboot" instead of rebooting and only posts what it would patch). Set it to `false` when everything looks right.

## Test
```bash
docker build --build-arg DEV=true -t aipatch:dev . && docker run --rm aipatch:dev python -m pytest -q
```
