# External Repository Targets (`kind: repo`) Design Specification

Design plan for onboarding external Git repositories (such as `tortoises-pyxis-tlm`) into `gitops-evolver` with minimal per-project code changes.

## 1. Goals & Non-Goals

- **Goals:**
  - Support standalone Git repositories mirrored on Forgejo alongside existing `stack` (`testudines-stacks/stacks/*`) and `vault` (`study-vault`) targets.
  - Register, edit, and enable projects declaratively via a single persistent `targets.yaml` file and an Evolver Web UI form.
  - Keep `evolver-worker` unprivileged (no Docker socket, no SSH keys, no direct write access to live repos or remote hosts).
  - Run project-specific verification gates (`allowed_paths`, `protected_paths`, `compile_check`, `test_cmd`, optional `smoke_cmd`) inside isolated per-repo virtual environments on `data-nosync`.
  - Support optional remote deployment via SSH using a dedicated deploy key and a deploy script on the repository's `deploy` branch (only for projects that define a `deploy` branch and remote deploy config).
- **Non-Goals:**
  - Replacing `stack` self-protected invariants (`PROTECTED_STACKS`: `gitops-evolver`, `dockge`, `tailscale`).
  - Sharing OAuth homes, `quota.db`, or Forgejo SSH keys with remote deployment credentials.

## 2. Target Registry (`targets.yaml`)

- **Host path:** `/mnt/data-sync/gitops-evolver/targets.yaml` (backed up on `data-sync`).
- **Container mounts:**
  - `evolver-web`: read-write (managed via Web UI form with schema validation and atomic write).
  - `evolver-worker`: read-only (`:ro`).
  - `gitops-deployer`: read-only (`:ro`).
- **Hardcoded safety guard:** `PROTECTED_STACKS` (`gitops-evolver`, `dockge`, `tailscale`) are always rejected regardless of `targets.yaml` contents.

### Proposed Schema

```yaml
version: 1
targets:
  tortoises-pyxis-tlm:
    kind: repo
    enabled: true
    description: "Pyxis telemetry Streamlit app on Toradex Verdin i.MX8MP"
    git:
      remote: forgejo
      repo_url: "ssh://git@forgejo:2222/Musislik/tortoises-pyxis-tlm.git"
      default_branch: master
      deploy_branch: deploy # optional; only fast-forwarded if configured and present in the repo
    paths:
      allowed:
        - "src/**"
        - "tests/**"
        - "test_*.py"
        - "requirements*.txt"
        - "Dockerfile"
        - "docker-compose*.yml"
        - "docs/**"
        - "README.md"
      protected:
        - ".env*"
        - ".git/**"
        - "*.key"
        - "*.pem"
        - "*.db"
        - "data/**"
        - "ts-data/**"
    verify:
      venv_enabled: true
      requirements_files:
        - "requirements.txt"
        - "requirements-dev.txt"
      compile_check: true
      test_cmd: "pytest"
      smoke_cmd: "" # optional
    deploy:
      enabled: true
      mode: ssh_script # "none" | "ssh_script"
      host: "<verdin-ip-in-10.20.0.0>"
      port: 22
      user: "torizon"
      ssh_key_path: "/ssh/id_ed25519_deploy_pyxis"
      known_hosts_path: "/ssh/known_hosts_deploy"
      remote_script: "/home/torizon/pyxis-tlm/deploy.sh"
      health_url: "" # optional HTTP check if reachable from deployer
      health_timeout_sec: 90
```

## 3. Isolated Verification in `evolver-worker`

1. **Workspace & Source:** `evolver-worker` creates an isolated sandbox copy under `/work/dev-sandboxes/<job-id>/` on `data-nosync` from a read-only mirror snapshot.
2. **Per-Repo Virtualenv Cache:**
   - Stored under `/work/venvs/<target-name>/` on `data-nosync`.
   - Keyed by a SHA-256 hash of the configured `requirements_files`. Rebuilt only when the requirements hash changes (or when the venv does not exist).
   - Keeps the base `evolver-worker` Docker image small and isolates dependencies across projects (e.g., `streamlit`, `pyserial`, `pytest` for `tortoises-pyxis-tlm`).
3. **Generic 5-Gate Pipeline:**
   - **Gate 1 (Path policy):** Reject any change outside `paths.allowed` or matching `paths.protected`, plus symlink/traversal escapes.
   - **Gate 2 (Syntax/Compile):** Run `py_compile` for modified `.py` files when `compile_check: true` (and YAML parse check for `.yml`/`.yaml`).
   - **Gate 3 (Tests):** Run `verify.test_cmd` inside the target's cached virtualenv (with a timeout and sanitized environment).
   - **Gate 4 (Optional smoke check):** Run `verify.smoke_cmd` if configured.
   - **Gate 5 (Diff sanity):** Enforce non-empty diff, ASCII/secret checks, and protect deletion of critical entrypoints.

## 4. Branch Flow (External Repository)

All branch operations apply to the **specific external repository** (not `testudines-stacks`):

1. Worker proposes edits on `agent/proposal-<id>`.
2. `evolver-web` pushes the proposal branch to Forgejo for review.
3. On **Approve** in Web UI:
   - Merge `agent/proposal-<id>` into `git.default_branch` (e.g., `master` or `main`).
   - **Conditional `deploy` branch update:** Only if `git.deploy_branch` is configured **and** the branch already exists in the remote repository, fast-forward `deploy` to the merged commit. Projects without a `deploy` branch stop after merging to `default_branch`.
   - **Conditional remote deploy:** Only if `deploy.enabled: true` and `deploy.mode: ssh_script`, `evolver-web` calls `gitops-deployer` to execute the remote deployment.

> **Note on `github-sync.py`:** By default, `github-sync.py` pushes only `main,master,releases` back to GitHub. A `deploy` branch remains local to Forgejo unless mirror rules are explicitly extended.

## 5. Remote Deployment (`gitops-deployer`)

- **Dedicated SSH Key:** Remote deployment uses a **new, dedicated SSH key** (stored under `/mnt/data-sync/gitops-evolver/ssh/` and mounted read-only into `gitops-deployer`), separate from the Forgejo Git key.
- **Deploy Script on `deploy` Branch:**
  - Triggered over SSH by `gitops-deployer` (`ssh -o BatchMode=yes -o StrictHostKeyChecking=yes ...`).
  - Runs `git pull --ff-only` on the target host, rebuilds/restarts only the application service (e.g., `docker compose -f docker-compose.prod.yml up -d --build app`), runs local health checks, and rolls back to the previous commit/image tag on failure.
- **Pilot Target (`tortoises-pyxis-tlm`) Network Note:**
  - `pyxis-verdin` does not currently use Tailscale; it resides on the `10.20.0.0` subnet propagated/routed via the laptop (`ntb`). Remote SSH deploy requires that route to be reachable from `testudines-vm` (otherwise the merge succeeds and the deploy step reports unreachable host without reverting the Git merge).

## 6. Implementation Phases

1. **Phase 1 (Registry & Validation):** Add `targets.yaml` loader, schema validator, and `kind: repo` support in `evolver/targets.py` (keeping `PROTECTED_STACKS` locked).
2. **Phase 2 (Worker Venvs & Generic Gates):** Add `/work/venvs/<target>/` caching and declarative `verify` gates in `evolver/sandbox.py`.
3. **Phase 3 (Web UI Target Management):** Add a Targets page/form in `evolver-web` to add, edit, and toggle `targets.yaml` entries atomically.
4. **Phase 4 (Conditional `deploy` Branch + SSH Deployer):** Extend `evolver-web` merge flow (fast-forward `deploy` only if present) and add `ssh_script` execution with dedicated deploy key in `deployer/app/main.py`.
5. **Phase 5 (Pilot Onboard):** Add `deploy.sh` on a `deploy` branch of `tortoises-pyxis-tlm`, generate the dedicated SSH key, register it in `targets.yaml`, and verify end-to-end.
