# quizdon-backend

QUIZ DON game server (VM 102, `10.10.40.187`, Sandbox VLAN 40). Two containers from `deploy/compose.yml` of the quiz_don repo: `server` (WebSocket, TCP 8080 only inside Docker) and `tunnel` (cloudflared). Public address `wss://quizdon.splitpack.de`, health check `https://quizdon.splitpack.de/health`. The VM publishes no port; the tunnel connects out. Game state lives in memory only, nothing to back up; a restart ends running games. Network rules: `docs/network-access.md`.

Only one tunnel connector per token: stop every other copy (laptop, Hetzner VPS) before the first run, otherwise players land on servers with separate tables.

## Deploy or update (jukebox, `ansible/`)

Needs Docker on jukebox (same CPU architecture as the VM) and a checkout of quiz_don at `~/git/quiz_don`, or pass `-e quiz_don_repo=<path>`.

The tunnel token is the password of the Bitwarden item `quiz_don_tunnel_item` in `ansible/quizdon-backend.yml`.

Check out the wanted quiz_don revision, then:
```bash
set +x; BW_SESSION=$(bw unlock --raw) && export BW_SESSION && ansible-playbook quizdon-backend.yml
```

Done when the last task reports the health check as `ok`. Containers restart on boot (`restart: unless-stopped`).

The playbook also hardens the VM:
- time from OPNsense, apt over HTTPS, Docker from download.docker.com
- daily security updates; reboot at 04:00 (Europe/Berlin) when an update requires it, which ends running games
- SSH: keys only, no root, only `matthis`
- Docker defaults: `no-new-privileges`, no inter-container traffic on the default bridge, `live-restore`, logs 3 × 10 MB
- the run fails if a container publishes a port

## Rotate the tunnel token

1. Cloudflare Zero Trust → Networks → Tunnels → `quiz-don` → refresh the token.
2. Put the new token into the Bitwarden item.
3. Run the playbook again; it rewrites `/opt/quiz-don/.env` and recreates the tunnel container.

## On the VM

```bash
cd /opt/quiz-don && sudo docker compose ps && sudo docker compose logs --tail 50
```
