# Running CTMC 24/7 on Azure (paper only)

The bot runs on one small Linux VM in Docker. GitHub Actions tests every push; pressing
**Run workflow** builds the image, pushes it to GitHub Container Registry and restarts the bot on the VM.
Nothing here can trade real money: this release refuses `--live` in code and needs no wallet key.

Why a VM and not Container Apps: the bot is one always-on process that keeps its state in SQLite files and
holds a file lock so only one runner touches them. That fits a VM's own disk. Azure for Students lists a
Linux B1s VM among its free services (750 hours a month); check the free services page in the portal for
the current terms before you create anything.

## 1. Create the VM (portal)

- Image Ubuntu Server 24.04 LTS, size **B1s**, authentication **SSH public key**, username e.g. `ctmc`.
- Inbound ports: **SSH (22) only**. The market-only bot needs no other open port.
- Note the public IP.

## 2. One-time setup on the VM

```sh
scp deploy/vm-setup.sh ctmc@<VM_IP>:
ssh ctmc@<VM_IP> 'sudo bash vm-setup.sh ctmc'
```

Then log back in and fill `/opt/ctmc/ctmc.env` (it is chmod 600 and never leaves the VM):

```
JUPITER_API_KEY=          # required for --market-only (free at portal.jup.ag)
SOLANA_RPC_URL=           # a Helius or other reliable RPC URL is strongly recommended
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=         # your numeric Telegram ID
TELEGRAM_OWNER_ID=        # same numeric ID
```

## 3. GitHub secrets (repo Settings, Secrets and variables, Actions)

| Secret | Value |
|---|---|
| `AZURE_VM_HOST` | the VM's public IP |
| `AZURE_VM_USER` | `ctmc` |
| `AZURE_VM_SSH_KEY` | a private key made just for deploys (`ssh-keygen -t ed25519 -f ctmc_deploy`); put `ctmc_deploy.pub` in the VM's `~/.ssh/authorized_keys` |
| `AZURE_VM_KNOWN_HOSTS` | output of `ssh-keyscan <VM_IP>`, so the job only talks to your VM |

## 4. Deploy

Actions tab, **Test, build and deploy to Azure**, **Run workflow** on this branch.

## Day to day

```sh
ssh ctmc@<VM_IP>
cd /opt/ctmc
docker compose logs -f runner      # watch the bot
docker compose ps                  # is it up?
docker compose stop                # stop it (clean shutdown)
```

Everything the bot remembers is in `/opt/ctmc/data`. Back that folder up before you delete the VM.
