# Othman always answers: Windows PC first, box as standby

Othman's box can pause when it is idle, and a paused bot cannot answer. With **no account and no cost**, the Windows PC runs
a second copy of the Telegram bot and is the **preferred leader** (`OTHMAN_LEASE_PREFER=1`): while the PC is on, it answers, runs
the scheduled tasks and the token-free Mizan exam (`/فحص`, `/exam`). The box stays as an automatic standby: if the PC is off, the
box takes the lease within about a minute and hands it back when the PC returns. Both hosts share one **leader lease**; nothing is
answered twice. `/status` shows which machine is answering (device, role, preferred host, model chain; never a secret).
Only Groq is used. Install with `-Standby` to make the PC a plain standby instead.

## How it stays safe

* The lease is one small JSON file on a separate branch `lease` of the private sync repo (`leases/lease.json`), written with the
  GitHub contents API using the file `sha` as a compare-and-swap token (a lost race gets 409 and the host becomes a follower).
* TTL 60 s, renewed every 20 s, with an 8 s safety margin. Time is the local clock plus the skew measured from GitHub's `Date`
  header (a paused VM's monotonic clock barely moves, so wall clock is used).
* Only the leader polls Telegram. The lease also carries the offset of the last handled update, so a new leader never repeats an
  answer. A graceful stop releases the lease at once.
* Background tasks run only on the leader; when a host takes over, tasks the old leader left "running" are queued again.
* If the lease store cannot be reached the host keeps leading only until its lease expires, then stays silent.

Settings (all optional): `OTHMAN_LEASE=0` turns it off, `OTHMAN_LEASE_TTL`, `OTHMAN_LEASE_RENEW`, `OTHMAN_OWNER_ID`
(a second host learns the owner without `/start`).

## Install on the PC (one command, PowerShell)

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/calibrated-assistant/calibrated-assistant/main/scripts/install-othman-bot.ps1))) -OwnerId <YOUR_TELEGRAM_USER_ID>
```

It reads `GROQ_API_KEY` and `OTHMAN_SYNC_TOKEN` from the Claude Desktop config (`mcpServers.othman.env`), asks once for the
Telegram bot token (hidden), stores them encrypted for your Windows user only (DPAPI) in `%LOCALAPPDATA%\Othman`, and registers
a hidden scheduled task **Othman Bot** (at logon, restarts on failure). Preview with `-DryRun`; remove with `-Uninstall`.
The PC bot uses its own data folder and device name `pc`. Verify in Telegram: `/status` should show `device: pc`, `role: leader`. Voice replies need ffmpeg on the PC; without it Othman sends text.

## Always-on without your PC (needs an account)

Render free web services sleep after 15 minutes idle and free plans have no background workers; a paid worker starts around $7/month. Fly.io bills the smallest always-on machine at about $2.19/month (256 MB; 512 MB about $3.69). Hetzner Cloud lists about €5.99/month for a 2 vCPU / 4 GB server (checked 5 Dec 2026; prices moved twice in 2026). All need an account and a card.
