#!/bin/sh
# Put one commit of this repo on the VM by hand, for the days when GitHub has no machine for the
# "Run workflow" button. Run it as root on the VM (Azure portal: the VM, Run command, RunShellScript)
# with the commit to deploy:
#
#   curl -fsSL https://raw.githubusercontent.com/bIipn/CTMC/<commit>/deploy/manual-deploy.sh | sh -s -- <commit>
#
# It does on the VM what the workflow's deploy job does from GitHub: fetch the public code at that
# commit, build the image from its Dockerfile, copy its compose file and restart the services. It reads
# and writes no secret: the bot's keys stay in ctmc.env as the last workflow deploy wrote them. The
# running bot is touched only once the image is built, so a build that fails leaves it as it was.
# It runs no tests: deploy only a commit whose tests have passed. Paper only, like every deploy.
# It prints no paper results either. After a commit that starts a setup from a clean record
# (perps.fresh_start), the record before it is in data/perps-archive on the VM (deploy/AZURE.md).
set -eu

sha="${1:-}"
dir="${CTMC_DIR:-/opt/ctmc}"
image=ghcr.io/biipn/ctmc
export HOME="${HOME:-/root}"                     # a bare root shell may have none, and docker wants one

work=""
step="checking the request"
state="Nothing on the VM was changed."
finish() {
  code=$?
  [ -z "$work" ] || rm -rf "$work"
  [ "$code" -eq 0 ] || echo "FAILED while $step. $state"
  exit "$code"
}
trap finish EXIT

case "$sha" in
  ""|*[!0-9a-f]*) echo "usage: manual-deploy.sh <full commit sha>"; exit 2 ;;
esac
[ "${#sha}" -eq 40 ] || { echo "usage: manual-deploy.sh <full commit sha> (40 characters)"; exit 2; }
[ -f "$dir/ctmc.env" ] || { echo "no $dir/ctmc.env: the workflow has to deploy to this VM once before this script can"; exit 1; }

work=$(mktemp -d)
step="fetching the code"
echo "1/3 Fetching the code at $sha"
curl -fsSL "https://github.com/bIipn/CTMC/archive/$sha.tar.gz" | tar xz -C "$work" --strip-components=1
[ -f "$work/Dockerfile" ] || { echo "the code has no Dockerfile"; exit 1; }
[ -f "$work/deploy/docker-compose.yml" ] || { echo "the code has no deploy/docker-compose.yml"; exit 1; }

step="building the image"
echo "2/3 Building the image (a few minutes on a small VM)"
docker build --quiet --build-arg "GIT_SHA=$sha" -t "$image:latest" "$work"     # one tag: the replaced image is pruned below

step="restarting the services"
state="The new image is built, so running this again finishes the job. The services that were running still run the old one."
echo "3/3 Restarting the services"
cat "$work/deploy/docker-compose.yml" > "$dir/docker-compose.yml"     # written through, so the file keeps its owner
cd "$dir"
docker compose up -d --remove-orphans
docker image prune -f > /dev/null
docker compose ps
echo "DONE: commit $sha is running."
