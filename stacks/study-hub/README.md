# Study Hub (`stacks/study-hub`)

Server-side study assistant, Syncthing vault synchronization, Diff Review queue, Anki `.apkg` exporter, two-horizon `agy` quota controller, and Dual-Bank sandboxed self-improvement engine on `testudines-vm`.

## Storage & Backup Separation
- **Backed up (`/mnt/data-sync`):**
  - `/mnt/data-sync/study-vault` (`/vault`) - Git-backed Markdown vault, templates, `99_Prilohy/*_Imgs/`, `99_Prilohy/*_Calc/`, and study PDFs synced via Syncthing.
  - `/mnt/data-sync/study-hub` (`/data`) - SQLite queue/diff/proposal DB (`study_hub.db`), persistent `agy` CLI OAuth home (`/data/home`), and Dual-Bank approved overlay releases/patches (`/data/app-overlay`).
  - `/mnt/data-sync/study-syncthing` - Syncthing config & certificates.
- **Excluded from backups (`/mnt/data-nosync`):**
  - `/mnt/data-nosync/study-hub-work` (`/work`) - ephemeral Git worktrees (`/work/worktrees`), isolated dev sandboxes (`/work/dev-sandboxes`), queued uploads (`/work/uploads`), slide dumps/logs (`/work/tmp`), generated `.apkg` packages (`/work/exports`), and `agy` runtime logs/caches/conversations (`/work/agy-runtime/{brain,cache,conversations,crashes,log}`, symlinked from `/data/home/.gemini/antigravity-cli/`).

## Two-Horizon `agy` Quota & 5h-Window Phase Controller (`app/quota.py`)
- Evaluates both independent `agy usage` pools (`Gemini Models` and `Claude and GPT models`) across **5-hour (`5h`)** and **Weekly (`7d`)** limits.
- Protects interactive daytime availability inside `agy_active_window` (default `08:00-22:00`) and a linear weekly reserve plus configurable extra user buffer days (`agy_weekly_extra_buffer_days`, default `+1.0` day).
- **Planned Morning `5h` Reset Anchor (`agy_5h_reset_anchor`, default `09:00`):** Starts the morning `5h` window ~5 hours prior (`04:00`) and stops at `agy_daytime_5h_reserve_pct` (`30%`), so the user starts the morning with `30%` ready and receives a `100%` reset at `09:00`.
- **Daytime Pre-Reset Sprints & Multi-5h-Window Pacing:** Drains excess `5h` quota shortly before a daytime `5h` reset (`agy_pre_reset_5h_minutes`, default `60 min`, keeping `15%` floor) when weekly surplus exists, and continuously recalculates remaining `5h` windows before Weekly Reset so large remaining weekly balances never expire unused.

## 4-Tier Idle Drain Cascade & Dual-Bank Sandbox (`app/sandbox.py`, `app/supervisor.py`)
When user queues are empty and drain budget is available, Study Hub dispatches at most one task at a time:
1. User-queued jobs (+ auto-revived `paused_quota` jobs after reset).
2. `00_Inbox/` triage into structured notes (staging raw inbox cleanup via Diff Review).
3. Random untouched note/section audit across user-selected **Active Subjects** (`active_subjects`).
4. Evening/idle **Sandboxed System Improvement** inside `/work/dev-sandboxes/`, gated by 5 automated checks (`whitelist`, `py_compile`, `pytest`/`unittest`, full production vault `validate_notes.py --verify-calc`, and FastAPI HTTP smoke test) and deployed on 1-click approval via `app/supervisor.py` (with `/api/health` startup watchdog rollback to immutable `/app` Bank A).

## Ports & Access (Tailscale + Localhost Only)
- Study Hub Web UI & API: `127.0.0.1:3040` and `${TAILSCALE_IP}:3040`
- Syncthing Web GUI: `127.0.0.1:8384` and `${TAILSCALE_IP}:8384`
- Syncthing Sync Protocol: `22000/tcp`, `22000/udp`

## One-Time Headless `agy` Sign-In
To use your Antigravity quota directly on the server:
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
