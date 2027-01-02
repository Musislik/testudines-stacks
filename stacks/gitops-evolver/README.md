# Testudines GitOps Evolver & Central `agy-quota` Platform

Top-level homelab GitOps evolution platform for `testudines-stacks` and `study-vault`.
For the complete 2-layer per-pool quota scheduling and model selection specification, see [QUOTA_ALGORITHM.md](QUOTA_ALGORITHM.md).
For the planned external repository targets (`kind: repo`, `targets.yaml`, conditional `deploy` branch, and SSH deploy) design, see [EXTERNAL_TARGETS.md](EXTERNAL_TARGETS.md).

## Host Setup

- Set `TAILSCALE_IP` in this stack's `.env` to the host's Tailscale IPv4 address. `evolver-web` binds only to `127.0.0.1:3050` and `${TAILSCALE_IP}:3050`; it does not bind to every host interface.
- Keep `AGY_HOME_DIR` pointed at the existing Study Hub `agy` home (default: `/mnt/data-sync/study-hub/home`) for `agy-quota` (Person A, used by `study-worker`).
- Keep `EVOLVER_AGY_HOME_DIR` pointed at a **separate** `agy` home (default: `/mnt/data-sync/evolver-agy-home`, mode `0700`, UID/GID `1000:1000`) for `agy-quota-evolver` and `evolver-worker` (Person B). Do **not** share OAuth homes, `quota.db`, or implement cross-account failover between the two instances.
- Per-instance default `agy` models are set via environment variables in `compose.yaml`:
  - `agy-quota` (Account A, Study Hub): `AGY_DEFAULT_GEMINI_MODEL` (default `gemini-helium-high`), `AGY_DEFAULT_CLAUDE_MODEL` (default `claude-sonnet-5-5-high`).
  - `agy-quota-evolver` (Account B, GitOps Evolver): `EVOLVER_AGY_DEFAULT_GEMINI_MODEL` (default `gemini-pro-orchestrator-neon`), `EVOLVER_AGY_DEFAULT_CLAUDE_MODEL` (default `claude-sonnet-5-5-high`).
- Set a private `DEPLOYER_INTERNAL_TOKEN` in this stack's untracked `.env`.
- The external Docker networks `agent-bus` and `forgejo-net` must exist before starting this stack. The Study Hub and GitOps Evolver services use `agent-bus` for internal API calls.

## Architecture (5 Single-Purpose Containers)

1. **`agy-quota` (`:8090`, internal `agent-bus`):** Dedicated SSOT 2-layer per-pool quota scheduler, model selector, and lease store for `study-worker` (Account A, `/mnt/data-sync/agy-quota`). Returns `recommended_pool` and `recommended_model` directly from `/api/lease/acquire`.
2. **`agy-quota-evolver` (`:8090`, internal `agent-bus`):** Dedicated SSOT 2-layer per-pool quota scheduler, model selector, and lease store for `evolver-worker` (Account B, `/mnt/data-sync/agy-quota-evolver`). Strictly isolated from `agy-quota` with no failover.
3. **`evolver-worker` (unprivileged, `agent-bus` only):** Runs AI agents in isolated `/work/dev-sandboxes/` (on `data-nosync`) using Account B (`EVOLVER_AGY_HOME_DIR`) and executes 5-gate verification (whitelist + YAML validation, `py_compile`, `pytest`, `validate_notes.py --verify-calc`, FastAPI smoke check). Scheduling timing is owned solely by `agy-quota-evolver`; Evolver enforces only `sandbox_enabled`, `sandbox_cooldown_hours`, and `sandbox_max_pending`. Recovers orphaned `running` jobs on startup. Has **zero** `docker.sock`, **zero** Forgejo SSH keys, and **zero** write access to `/vault` or live stacks.
4. **`evolver-web` (`:3050`, `127.0.0.1` + `TAILSCALE_IP`):** Web UI & GitOps control plane for reviewing proposals, configuring `agy-quota-evolver` (Account B) quota and model settings, managing `agent/proposal-*` branches on Forgejo, and triggering 1-click Approve & Deploy / Rework / Reject / Revert.
5. **`gitops-deployer` (`:8095`, internal `agent-bus`):** The **only** container with `/var/run/docker.sock`. Protected by `DEPLOYER_INTERNAL_TOKEN`, restricted to `EVOLVER_ALLOWED_STACKS` (forbids self-deploying `gitops-evolver`), tags `:rollback` images before building, verifies post-deploy container + HTTP healthchecks, and automatically rolls back on failure.

## Least-Privilege Mount Isolation

`evolver-worker` mounts **only** `/data/db` (SQLite WAL), `/work` (`data-nosync`), `/agy-home`, `/vault:ro`, and `/stacks-src:ro`. It has zero mount access to `/data/ssh`, `/data/repos`, `DEPLOYER_INTERNAL_TOKEN`, or `/var/run/docker.sock`.
