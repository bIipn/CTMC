# Running CTMC 24/7 on Azure (paper only)

The bot runs on one small Linux VM in Docker. GitHub Actions tests every push; pressing
**Run workflow** builds the image, pushes it to GitHub Container Registry and restarts the bot on the VM.
Nothing here can trade real money: this release refuses `--live` in code and needs no wallet key.

Why a VM and not Container Apps: the bot is one always-on process that keeps its state in SQLite files and
holds a file lock so only one runner touches them. That fits a VM's own disk. Azure for Students lists a
Linux B1s VM among its free services (750 hours a month); check the free services page in the portal for
the current terms before you create anything.

## 1. Create the VM (portal)

- Image Ubuntu Server 24.04 LTS, size **B1s**, authentication **SSH public key**, username `ctmc`.
- Inbound ports: **SSH (22) only**. The market-only bot needs no other open port.
- Advanced tab, **Custom data**: paste `deploy/cloud-init.sh`. It installs Docker, adds swap and makes
  `/opt/ctmc` on first boot. (`deploy/vm-setup.sh` does the same by hand on a VM that already exists.)
- Note the public IP.

## 2. GitHub secrets (repo Settings, Secrets and variables, Actions)

| Secret | Value |
|---|---|
| `AZURE_VM_HOST` | the VM's public IP |
| `AZURE_VM_USER` | `ctmc` |
| `AZURE_VM_SSH_KEY` | the private half of the SSH key the VM was created with |
| `AZURE_VM_KNOWN_HOSTS` | optional: `ssh-keyscan <VM_IP>`. Without it the first deploy trusts the key the VM shows |
| `JUPITER_API_KEY` | required (free at portal.jup.ag) |
| `SOLANA_RPC_URL` | a Helius or other reliable RPC URL; falls back to the public one |
| `TELEGRAM_BOT_TOKEN` | from @BotFather |
| `TELEGRAM_CHAT_ID` | your numeric Telegram ID |
| `TELEGRAM_OWNER_ID` | the same numeric ID |

Each deploy writes the last five into `/opt/ctmc/ctmc.env` on the VM (readable only by `ctmc`).

## 3. Deploy

Actions tab, **Test, build and deploy to Azure**, **Run workflow** on this branch.

The workflow's log shows the VM's own numbers. Before the restart, the step *Print the replaced setup's paper results*
shows what the replaced setup made from its deploy to this one, day by day, and the last 30 days. After it, *Print what
runs now* shows the new engine's status once it beats. Both read the bot's own record and change nothing; if one fails,
the deploy still stands. The log is public, like the repository, and holds paper results only.

A setup that starts from a clean record (`perps.fresh_start` in `config.yaml`, [what it does](../docs/PERPS.md#trading-setups-now-and-before))
empties the paper accounts at its first start: the status under *Print what runs now* then has a `Fresh start` line,
and every account is back at its starting money. The record before it is kept on the VM in
`/opt/ctmc/data/perps-archive/before-<value>/` and reads with the ordinary report:

```sh
cd /opt/ctmc
docker compose exec -T checkin python -m ctmc perps report --data-dir data/perps-archive/before-08 --days 30
```

The bot trades from then on. The workflow stays yellow a little longer: its last job looks in every five minutes until
the "follow the buyers" account holds trades, about 20 minutes after its first start, and prints them.

### When GitHub has no machine for the workflow

If the run stays on "Queued" and no job starts, the same deploy can be done by hand on the VM. In the Azure portal open
the VM, **Run command**, **RunShellScript**, paste this one line with the commit to deploy (all 40 characters, from the
branch's list of commits), and press **Run**:

```sh
curl -fsSL https://raw.githubusercontent.com/bIipn/CTMC/claude/gallant-fermat-i6tcmn/deploy/manual-deploy.sh | sh -s -- <commit>
```

A few minutes later the output ends with `DONE: commit ... is running.` The script, [manual-deploy.sh](manual-deploy.sh),
builds the image on the VM from the public code and restarts the services the way the workflow does. It touches no
secret and runs no tests, so deploy only a commit whose tests have passed. If it stops with `FAILED`, it says whether
anything on the VM was changed. A run of the workflow that starts later deploys again over it, which is harmless.

It prints no paper results. When the commit starts a setup from a clean record, read the replaced setup's results
afterwards from the folder the record was put into, with the report line above.

## Day to day

```sh
ssh ctmc@<VM_IP>
cd /opt/ctmc
docker compose logs -f runner      # watch the bot
docker compose ps                  # is it up?
docker compose stop                # stop it (clean shutdown)
```

Everything the bot remembers is in `/opt/ctmc/data`. Back that folder up before you delete the VM.

## Perps paper desk

The BTC/ETH/SOL perpetuals paper desk runs as its own `perps` service next to the runner. How to add it from
`deploy/docker-compose.perps.example.yml`, the checks to run on the VM before its first start
(`python -m ctmc perps status --probe`) and troubleshooting: [docs/PERPS.md](../docs/PERPS.md).
