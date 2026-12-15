# Testudines GitOps Evolver & Central `agy-quota` Platform

Top-level homelab GitOps evolution platform for `testudines-stacks` and `study-vault`.

## Architecture (4 Single-Purpose Containers)

1. **`agy-quota` (`:8090`, internal `agent-bus`):** Single owner of Antigravity CLI (`agy`) 2-horizon (5h + Weekly) scheduling, daytime reserve protection, morning 5h reset anchoring, and TTL mutual-exclusion leases across `study-worker` and `evolver-worker`.
2. **`evolver-worker` (unprivileged, `agent-bus` only):** Runs AI agents in isolated `/work/dev-sandboxes/` (on `data-nosync`) and executes 5-gate verification (whitelist + YAML validation, `py_compile`, `pytest`, `validate_notes.py --verify-calc`, FastAPI smoke check). Has **zero** `docker.sock`, **zero** Forgejo SSH keys, and **zero** write access to `/vault` or live stacks.
3. **`evolver-web` (`:3050`, `127.0.0.1` + `TAILSCALE_IP`):** Web UI & GitOps control plane for reviewing proposals, managing `agent/proposal-*` branches on Forgejo, and triggering 1-click Approve & Deploy / Rework / Reject / Revert.
4. **`gitops-deployer` (`:8095`, internal `agent-bus`):** The **only** container with `/var/run/docker.sock`. Protected by `DEPLOYER_INTERNAL_TOKEN`, restricted to `EVOLVER_ALLOWED_STACKS` (forbids self-deploying `gitops-evolver`), tags `:rollback` images before building, verifies post-deploy container + HTTP healthchecks, and automatically rolls back on failure.

## Least-Privilege Mount Isolation

`evolver-worker` mounts **only** `/data/db` (SQLite WAL), `/work` (`data-nosync`), `/agy-home`, `/vault:ro`, and `/stacks-src:ro`. It has zero mount access to `/data/ssh`, `/data/repos`, `DEPLOYER_INTERNAL_TOKEN`, or `/var/run/docker.sock`.
