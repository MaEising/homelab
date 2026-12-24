# QUIZ DON Server auf einer Homelab-VM (Ansible)

## Inhalt

| Datei | Zweck |
| --- | --- |
| `quiz-don.yml` | Playbook mit zwei Plays: 1. baut das Server-Image auf dem Controller, 2. richtet die VM ein und startet Server und Tunnel |
| `inventory.example.ini` | Vorlage: die VM gehört in die Gruppe `quiz_don` |
| `host_vars/quizdon-vm.example.yml` | Vorlage für den verschlüsselten Tunnel-Token |

## Harte Fakten

- **Dienst:** zwei Docker-Container per Compose (Projekt `quiz-don`): `server` (Image `quiz-don-server`, Node 22, WebSocket) und `tunnel` (`cloudflare/cloudflared:2026.12.2`).
- **Öffentliche Adresse:** `wss://quizdon.splitpack.de`, Health-Check `https://quizdon.splitpack.de/health` (HTTP 200). Die App hat diese Adresse fest eingebaut.
- **Netz eingehend:** nichts außer SSH für Ansible. Der Server lauscht auf TCP 8080 nur im Docker-Netz, auf der VM ist kein Port veröffentlicht.
- **Netz ausgehend:** Cloudflare-Tunnel auf Port 7844 (TCP und UDP, Ausweichweg 443), HTTPS zu `download.docker.com` und zu den Debian-Spiegeln.
- **Abgesichert:** beide Container ohne Ports, mit schreibgeschütztem Dateisystem, ohne Linux-Capabilities und mit `no-new-privileges`; der Server läuft als Benutzer `node`. Grenzen: Server 512 MB und 1 CPU, Tunnel 256 MB und 0,5 CPU, Logs je 3 × 10 MB.
- **Zustand:** nur im Arbeitsspeicher. Nichts muss gesichert werden; ein Neustart beendet laufende Spiele.
- **Auf der VM:** `/opt/quiz-don/` (root, 0750) mit `compose.yml`, `.env` (0600, `TUNNEL_TOKEN=…`) und `image.tar.gz`. Die Container starten nach einem Neustart über `restart: unless-stopped` von selbst, es gibt keine systemd-Unit und keinen Cronjob.
- **Nur ein Connector:** Mit demselben Token darf nirgends sonst ein Tunnel laufen (Laptop, Hetzner-VPS `/opt/quiz-don`), sonst landen die Spieler auf Servern mit getrennten Tischen.

## Was gebraucht wird

**VM:** Debian 12 oder 13 (amd64 oder arm64), 1 vCPU, 1 GB RAM, 5 GB Platte, SSH mit sudo.

**Controller** (der Rechner, auf dem `ansible-playbook` läuft):
- Ansible ab 2.15 (`ansible.builtin.deb822_repository`), keine weiteren Collections
- Docker, um das Image zu bauen
- ein Checkout von `quiz_don` (Branch `main` oder `develop`), übergeben als `quiz_don_repo`; daraus kommen `deploy/Dockerfile` und `deploy/compose.yml`
- Gleiche CPU-Architektur wie die VM, da das Image lokal gebaut wird (sonst `docker buildx --platform` nötig)

**Variablen:**

| Variable | Pflicht | Standard |
| --- | --- | --- |
| `quiz_don_tunnel_token` | ja, mit Vault verschlüsselt | – |
| `quiz_don_repo` | nein | `~/git/quiz_don` |
| `quiz_don_dir` | nein | `/opt/quiz-don` |
| `quiz_don_hostname` | nein | `quizdon.splitpack.de` |

**Token:** im Cloudflare-Dashboard unter Zero Trust → Networks → Tunnels → `quiz-don`. Route: `quizdon.splitpack.de` → `http://server:8080`.

## Ablauf

```sh
ansible-vault encrypt_string --name quiz_don_tunnel_token '<token>'   # in host_vars/<vm>.yml
# alte Kopie stoppen, z. B. auf dem Hetzner-VPS: cd /opt/quiz-don && sudo docker compose down
ansible-playbook quiz-don.yml -e quiz_don_repo=~/git/quiz_don --ask-vault-pass
```

Updates: in `quiz_don` den neuen Stand auschecken und denselben Befehl noch einmal ausführen. Das Image wird nur neu geladen und die Container nur neu erstellt, wenn sich etwas geändert hat.
