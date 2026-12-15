# Hundo API on the VPS (Step 24.2)

The API runs on the OVH VPS (`caller-vps`, reached over Tailscale) in Docker,
public ONLY through a Cloudflare Tunnel at **https://api.hundoai.app**.
The site stays on Vercel (https://hundoai.app). Supabase + Upstash are unchanged.

## Deploy a new version
```sh
deploy/deploy.sh          # from the Mac, anywhere in the repo (~1–2 min)
```
Ships files tracked in git (+ deploy/) as they are on disk, rebuilds, restarts.
New files must be `git add`-ed first. Never ships .env, data/ or web/.

## Layout on the VPS
| Path | What |
|---|---|
| `/opt/hundo/app/` | the code (replaced on every deploy) |
| `/opt/hundo/hundo.env` | the API's secrets — root-only (600), never in git |
| `/opt/hundo/tunnel.env` | `TUNNEL_TOKEN=…` only — root-only |
| volume `hundo_snapshots` | local snapshot copies (Supabase Storage is the source) |

## Why it's built this way (don't undo these)
- **No `ports:` in docker-compose.yml.** A published Docker port bypasses ufw and
  would put the API on the public IP. cloudflared reaches it inside the compose
  network and dials OUT to Cloudflare; the box keeps "Tailscale is the only way in".
- **`userns-remap` in /etc/docker/daemon.json.** Container root = host uid 100000,
  so even a container escape can't touch the bots in /opt/paperbot and /opt/caller.
  The sandbox child still drops to `nobody` inside the container.
- **`CLIENT_IP_HEADER=cf-connecting-ip`** (set in the compose file). Behind the
  tunnel X-Forwarded-For keeps whatever the client sent; rate limits must key on
  the header Cloudflare sets.
- **`mem_limit: 1536m`** so Hundo can never starve the two bots (box: 3.7 GB, no swap).
- Docker logs rotate (10 MB × 3) — daemon.json.

## Everyday commands (on the VPS: `ssh ubuntu@caller-vps`)
```sh
cd /opt/hundo/app/deploy
sudo docker compose -p hundo ps                 # status
sudo docker compose -p hundo logs -f api        # API logs
sudo docker compose -p hundo restart api        # restart
sudo nano /opt/hundo/hundo.env && sudo docker compose -p hundo up -d   # change a setting
sudo docker compose -p hundo exec -T -e PYTHONPATH=/app -e UPSTASH_REDIS_REST_URL= api python eval/test_sandbox.py
```

## Rollback to Render
Render's service still exists (asleep). Set Vercel's `VITE_API_URL` back to
`https://hundo-api.onrender.com` and redeploy the frontend.

## Tunnel
Created from the Mac with `cloudflared tunnel login` / `tunnel create hundo` /
`tunnel route dns hundo api.hundoai.app`; the token from `cloudflared tunnel token
hundo` is in tunnel.env. Where it sends traffic: `cloudflared.yml`.
