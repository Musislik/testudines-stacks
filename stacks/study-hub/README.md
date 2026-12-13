# Study Hub (`stacks/study-hub`)

Server-side study assistant, Syncthing vault synchronization, Diff Review queue, and Anki `.apkg` exporter on `testudines-vm`.

## Storage & Backup Separation
- **Backed up (`/mnt/data-sync`):**
  - `/mnt/data-sync/study-vault` (`/vault`) — Git-backed Markdown vault, templates, `99_Prilohy/*_Imgs/`, `99_Prilohy/*_Calc/`, and study PDFs synced via Syncthing.
  - `/mnt/data-sync/study-hub` (`/data`) — SQLite queue/diff DB (`study_hub.db`) and persistent `agy` CLI OAuth home (`/data/home`).
  - `/mnt/data-sync/study-syncthing` — Syncthing config & certificates.
- **Excluded from backups (`/mnt/data-nosync`):**
  - `/mnt/data-nosync/study-hub-work` (`/work`) — ephemeral Git worktrees (`/work/worktrees`), queued uploads (`/work/uploads`), slide dumps/logs (`/work/tmp`), generated `.apkg` packages (`/work/exports`), and `agy` runtime logs/caches/conversations (`/work/agy-runtime/{brain,cache,conversations,crashes,log}`, symlinked from `/data/home/.gemini/antigravity-cli/`).

## Ports & Access (Tailscale + Localhost Only)
- Study Hub Web UI & API: `127.0.0.1:3040` and `${TAILSCALE_IP}:3040`
- Syncthing Web GUI: `127.0.0.1:8384` and `${TAILSCALE_IP}:8384`
- Syncthing Sync Protocol: `22000/tcp`, `22000/udp`

## One-Time Headless `agy` Sign-In
To use your 5-day Antigravity quota directly on the server:
```bash
docker exec -it study-hub agy
```
Open the printed OAuth URL in your browser and sign in. Credentials persist under `/mnt/data-sync/study-hub/home`.

## Testing
```bash
# Inside container or local Python environment:
pytest tests/test_study_hub.py
# Or zero-dependency stdlib runner:
python3 -m unittest tests/test_study_hub.py
```
