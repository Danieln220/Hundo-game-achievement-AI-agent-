#!/bin/sh
# Ship this checkout to the VPS and rebuild/restart Hundo. Run from anywhere in
# the repo:  deploy/deploy.sh      (override the host with HUNDO_HOST=user@host)
# Ships files TRACKED in git (+ deploy/), as they are on disk — never .env, data/
# or other untracked files. web/ is skipped (Vercel builds the frontend).
set -eu
HOST=${HUNDO_HOST:-ubuntu@caller-vps}
cd "$(git rev-parse --show-toplevel)"
git diff --quiet HEAD -- . ':!web' || echo "note: deploying UNCOMMITTED changes"
{ git ls-files -c -z -- . ':!web'; printf 'deploy/docker-compose.yml\0deploy/cloudflared.yml\0'; } \
  | tar --null -czf - -T - \
  | ssh "$HOST" 'set -e
      sudo rm -rf /opt/hundo/app.new && sudo mkdir -p /opt/hundo/app.new
      sudo tar -xzf - -C /opt/hundo/app.new
      sudo rm -rf /opt/hundo/app && sudo mv /opt/hundo/app.new /opt/hundo/app
      cd /opt/hundo/app/deploy && sudo docker compose -p hundo up -d --build
      sudo docker image prune -f >/dev/null
      sudo docker compose -p hundo ps'
