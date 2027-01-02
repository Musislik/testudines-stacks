# Modular Study Hub Stack

Three single-purpose Docker containers for the VUT FEKT Obsidian/Markdown knowledge vault (`study-vault`):

1. **`study-web` (`:3040`, `Dockerfile.web`):** Lightweight FastAPI Web UI and REST API (multi-file upload, job queue, 4-action Diff Review + atomic batch approve, `/api/distill`, Anki `.apkg` export, calc verification). Has **zero** `agy` CLI, **zero** OAuth credentials, **zero** Forgejo SSH keys, and **zero** `docker.sock`.
2. **`study-worker` (`Dockerfile.worker`):** Isolated background pipeline running PyMuPDF extraction, 2-pass Anti-Balast generation (`agy` CLI / Gemini API / Claude API), `*_Calc/*.py` verification, and autonomous `00_Inbox/` triage & note audits. Resource-capped (`mem_limit: 4g`, `cpus: 2.0`, `pids_limit: 256`) and coordinated via central `agy-quota` leases.
3. **`study-syncthing` (`:8384`, `:22000/tcp+udp`):** P2P bidirectional sync of `/mnt/data-sync/study-vault` to Fedora PC and Android.

## Cross-Process Safety
- **SQLite WAL:** Shared `/mnt/data-sync/study-hub/study_hub.db` uses `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=15000;`.
- **Git File Lock:** `VaultManager` serializes Git operations across `study-web`, `study-worker`, and `evolver-web` via `fcntl.flock` on `/vault/.git/study-vault.lock`.
- **System Proposals & Deploy:** Handled above this stack by `stacks/gitops-evolver/` (`evolver-web` on `:3050`, `agy-quota-evolver`, `evolver-worker`, and `gitops-deployer`).
- **Quota Scheduling & Model Selection:** Managed strictly by `agy-quota` (Account A, default Gemini model `gemini-helium-high`, default Claude model `claude-sonnet-5-5-high`). See `../gitops-evolver/QUOTA_ALGORITHM.md` for the full 2-layer per-pool algorithm and trigger inventory.

## Existing Data & Access
- Existing vault, Study Hub database, Syncthing configuration, canonical PDF archive, and exports remain on their bind-mounted host paths. The refactor does not drop tables from an existing `study_hub.db`; legacy `system_proposals` rows remain in that database but are no longer shown by Study Hub.
- **Canonical PDF Archive & Selective Syncthing Sync:** Uploaded `.pdf` files are stored immediately on backed-up storage at `/mnt/data-sync/study-hub/pdfs/<Subject>/<clean_name>.pdf` (container path `/data/pdfs/`, outside Git and outside Syncthing by default). Processed `00_Inbox/*.pdf` items are archived automatically using the canonical subject inferred from the generated/staged notes. The independent `pdf_sync_subjects` setting (default `none`, managed in the **PDF Archiv** tab) mirrors only selected subjects into `/vault/99_Prilohy/<Subject>_PDFs/`; disabling a subject safely pulls back newer/added PDFs into `/data/pdfs/` before removing the vault copy so Syncthing frees space on PC and Android. Non-PDF uploads (whiteboard photos, `.txt`) stay ephemeral in `/work/uploads/` and are auto-cleaned 7 days after job completion unless referenced by active/failed jobs.
- **Legacy Migration:** Run `python3 -m app.pdfs migrate --dry-run` (then without `--dry-run`) inside `study-worker` to idempotently migrate existing `99_Prilohy/*_PDFs/` and `/work/uploads/*.pdf` files into `/data/pdfs/<Subject>/` and rewrite `study_hub.db` attachment paths.
- `AGY_HOME_DIR` defaults to the existing `/mnt/data-sync/study-hub/home` so existing `agy` OAuth state remains available for `study-worker` and its dedicated `agy-quota` instance (Account A). `gitops-evolver` runs strictly isolated on `EVOLVER_AGY_HOME_DIR` and `agy-quota-evolver` (Account B) with no shared tokens or failover.
- Keep `TAILSCALE_IP` set in this stack's `.env`: Study Hub and Syncthing continue binding their existing ports directly to the host's Tailscale IP, alongside their localhost bindings. Configure the same Tailscale IP for `evolver-web` in `stacks/gitops-evolver/.env` to expose its port `3050`.

## Running Tests
```bash
PYTHONPATH=. pytest tests/test_study_hub.py -v
```
