# Two-Layer Per-Pool `agy` Quota & Model Selection Algorithm

Authoritative specification for Antigravity CLI (`agy`) quota scheduling, mutual-exclusion worker leases, and model selection across `study-hub` and `gitops-evolver`.

## 1. Strict ToS Account Isolation

Two separate user accounts run on strictly isolated stacks and quota services:

| Stack | Account | Quota Service | Auth Home | Persistent DB | Work Dir (`data-nosync`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `study-hub` (`study-web`, `study-worker`) | Person A | `agy-quota:8090` | `AGY_HOME_DIR` (default `/mnt/data-sync/study-hub/home`) | `/mnt/data-sync/agy-quota/quota.db` | `/mnt/data-nosync/agy-quota-work` |
| `gitops-evolver` (`evolver-web`, `evolver-worker`) | Person B | `agy-quota-evolver:8090` | `EVOLVER_AGY_HOME_DIR` (default `/mnt/data-sync/evolver-agy-home`) | `/mnt/data-sync/agy-quota-evolver/quota.db` | `/mnt/data-nosync/agy-quota-evolver-work` |

Hard invariants:
- No shared OAuth homes, cookies, `quota.db`, or leases between Account A and Account B.
- Zero cross-account failover: exhausting Account A never routes work to Account B, and vice versa.
- Both `evolver-web` and `evolver-worker` default `AGY_QUOTA_URL` to `http://agy-quota-evolver:8090` (never `http://agy-quota:8090`).
- Each `agy-quota` instance is the Single Source of Truth (SSOT) for its account's `agy_*` settings and model selection. Workers do not duplicate `select_agy_model()` or re-invoke `agy usage` when `agy-quota` returns `recommended_model`.

## 2. Canonical Model Catalog & Per-Stack Defaults

`agy-quota` publishes the curated catalog in `GET /api/quota/status` and `GET /api/quota/settings` under `available_models`:

- **Gemini pool (`gemini`):**
  - `gemini-helium-medium`
  - `gemini-helium-high`
  - `gemini-helium-xhigh`
  - `gemini-pro-orchestrator-neon`
  - `gemini-pro-orchestrator`
  - `gemini-4-neon-high`
  - `gemini-4-neon-xhigh`
  - `gemini-4-carbon-high`
- **Claude pool (`claude`):**
  - `claude-sonnet-5-5-medium`
  - `claude-sonnet-5-5-high`
  - `claude-opus-5-5-medium`
  - `claude-opus-5-5-high`

Default models configured per `agy-quota` container via environment variables:

| Instance | `AGY_DEFAULT_GEMINI_MODEL` | `AGY_DEFAULT_CLAUDE_MODEL` | Rationale |
| :--- | :--- | :--- | :--- |
| `agy-quota` (Study Hub, Account A) | `gemini-helium-high` | `claude-sonnet-5-5-high` | Fast and quota-efficient for PDF ingestion, inbox triage, Pass 2 auditing, and Python-verified calculations. |
| `agy-quota-evolver` (GitOps Evolver, Account B) | `gemini-pro-orchestrator-neon` | `claude-sonnet-5-5-high` | Neon plans code/config architecture while a lighter executor runs routine edits and test loops. |

## 3. Settings Keys & Prefix Isolation

All `agy-quota` settings use the `agy_` prefix (except `drain_trigger_requested`) so merged API/UI dicts never collide with direct paid API settings stored in `study_hub.db` or `evolver.db` (`gemini_model` = `gemini-2.5-pro`, `claude_model` = `claude-3-7-sonnet-latest`).

| Key | Scope | Default | Validation / Range | Meaning |
| :--- | :--- | :--- | :--- | :--- |
| `agy_night_window` | Instance | `22:00-07:00` | `HH:MM-HH:MM` (`Europe/Prague`) | Local night interval (supports overnight wrap). Outside is daytime. |
| `agy_pool_mode` | Instance | `auto` | `auto` / `gemini` / `claude` | Pool eligibility mode (`auto` uses both pools). |
| `drain_trigger_requested` | Instance | `0` | `0` / `1` | One-shot manual drain override bypassing schedule guards. |
| `agy_gemini_model` | Gemini | Env default | Model ID string | Model passed to `agy --model` for Gemini pool. |
| `agy_gemini_day_protect_5h` | Gemini | `1` | `0` / `1` | Enforce daytime 5h reserve floor for Gemini pool. |
| `agy_gemini_day_5h_reserve_pct` | Gemini | `30` | Integer `0..100` | Daytime 5h floor `X1` (`100` blocks daytime drain completely). |
| `agy_gemini_night_drain_enabled` | Gemini | `1` | `0` / `1` | Allow night drain, weekly anchor, and last-night sprint for Gemini. |
| `agy_gemini_weekly_pct_per_day` | Gemini | `20` | Float `0..100` | Linear weekly user reserve slope (% per remaining day). |
| `agy_gemini_weekly_anchor_time` | Gemini | `""` | `""` / `"off"` / `HH:MM` | Weekly 7-day start time: `""` = midpoint of `agy_night_window`, `"HH:MM"` = explicit local time, `"off"` = disabled. |
| `agy_claude_model` | Claude | Env default | Model ID string | Model passed to `agy --model` for Claude pool. |
| `agy_claude_day_protect_5h` | Claude | `1` | `0` / `1` | Independent daytime 5h protection toggle for Claude pool. |
| `agy_claude_day_5h_reserve_pct` | Claude | `30` | Integer `0..100` | Independent daytime 5h floor `X1` for Claude pool. |
| `agy_claude_night_drain_enabled` | Claude | `1` | `0` / `1` | Independent night drain toggle for Claude pool. |
| `agy_claude_weekly_pct_per_day` | Claude | `20` | Float `0..100` | Independent linear weekly reserve slope for Claude pool. |
| `agy_claude_weekly_anchor_time` | Claude | `""` | `""` / `"off"` / `HH:MM` | Independent weekly 7-day start time for Claude pool. |

## 4. Per-Pool 5-Gate Evaluation Algorithm

Constant safety floor: `HARD_MIN_PCT = 5`.
All wall-clock window evaluations run in `Europe/Prague`. All reset timestamps are parsed as UTC and converted when compared against local night boundaries.

Given local time `now`, `night_window` producing `(in_night, night_start, night_end)`, and pool `P` (`gemini` or `claude`):

### Offline Fallback (No Telemetry)
If both `weekly_pct` and `five_hour_pct` are `None`:
- `can_run_immediate = True`
- `can_drain = in_night and P.night_drain_enabled`
- `reason` is `"offline_night_drain"`, `"offline_night_disabled"`, or `"offline_day_protected"`.

### Gate 1: Hard Floor
Let `eff_wk = int(weekly_pct)` if present else `100`, and `eff_5h = int(five_hour_pct)` if present else `100`.
- If `eff_wk < HARD_MIN_PCT` or `eff_5h < HARD_MIN_PCT`:
  - `can_run_immediate = False`
  - `can_drain = False`
  - `reason = "pool_exhausted"`
- Otherwise `can_run_immediate = True`.

### Linear Weekly Reserve Calculation
Let `is_weekly_active = (wk_dt is not None and wk_dt > utc_now)`.
- If `is_weekly_active`: `hours_to_weekly_reset = clamp((wk_dt - utc_now) / 3600, 0.0, 168.0)`.
- Else: `hours_to_weekly_reset = 168.0`.
- `weekly_reserve_pct = min(100.0, P.weekly_pct_per_day * (hours_to_weekly_reset / 24.0))`.
- `weekly_surplus_pct = float(eff_wk) - weekly_reserve_pct`.

Examples at `weekly_pct_per_day = 20`:
- 6 days left -> `weekly_reserve_pct = 100.0` (clamped; no surplus drain).
- 4 days left -> `weekly_reserve_pct = 80.0` (drain blocked at `79%`, allowed at `81%`).
- 12 hours left -> `weekly_reserve_pct = 10.0`.

### Gate 2: Inactive 7-Day Window & Weekly Anchor
If `not is_weekly_active`:
- If `P.night_drain_enabled` and `P.weekly_anchor_time.lower() != "off"`:
  - If `P.weekly_anchor_time` is valid `HH:MM`:
    - If that time falls inside `[night_start, night_end)`, anchor launch window is `[anchor_dt, night_end)`.
    - Otherwise (explicit daytime anchor), anchor launch window is `[anchor_dt, anchor_dt + 2h)`.
  - Else (`""` = auto): target is the midpoint of `[night_start, night_end)` (e.g., `02:30` for `22:00-07:00`), launch window is `[midpoint, night_end)`.
  - If `anchor_start <= now < anchor_end`:
    - `can_drain = True`, `is_weekly_anchor = True`, `priority_tier = 2`, `min_5h_floor_pct = HARD_MIN_PCT`, `reason = "weekly_anchor_start"`.
    - Only real queued or allowed autonomous work runs (no dummy ping prompts). Once the first real job executes, `agy` starts the 7-day rolling window (`hours_to_weekly_reset ~= 168 h`), and Gate 4 stops further drain naturally.
  - Else:
    - `can_drain = False`, `reason = "waiting_for_weekly_anchor"`.
- Else:
  - Proceed to Gate 4 / Gate 5 (if anchor is `"off"`, regular night/day rules apply; if night drain is disabled, night remains blocked).

### Gate 3: Last-Night Sprint
If `is_weekly_active and in_night and P.night_drain_enabled and wk_dt.astimezone(PRAGUE_TZ) <= night_end`:
- The weekly reset lands inside the current night window (before morning wakeup).
- Lift both weekly and 5h reserves down to `HARD_MIN_PCT = 5`:
  - `effective_weekly_reserve_pct = 0.0`
  - `weekly_surplus_pct = float(eff_wk)`
  - `min_5h_floor_pct = HARD_MIN_PCT`
  - `can_drain = True`, `is_last_night_sprint = True`, `priority_tier = 3`, `reason = "last_night_sprint"`.
- If manual daytime usage shifted the weekly reset into the afternoon instead, Gate 3 does not fire; Gate 4 + Gate 5 naturally drain surplus at night while leaving the small linear remainder for the remaining daytime hours.

### Gate 4: Weekly Reserve Guard
If `weekly_surplus_pct <= 0.0`:
- `can_drain = False`, `reason = "weekly_reserve_protected"`.

### Gate 5: Night vs. Day Check (When `weekly_surplus_pct > 0.0`)
- **Night (`in_night`):**
  - If `P.night_drain_enabled`: `can_drain = True`, `priority_tier = 1`, `min_5h_floor_pct = HARD_MIN_PCT`, `reason = "night_drain"`.
  - Else: `can_drain = False`, `reason = "night_drain_disabled"`.
- **Day (`not in_night`):**
  - If `P.day_protect_5h`:
    - `min_5h_floor_pct = P.day_5h_reserve_pct`.
    - If `eff_5h > P.day_5h_reserve_pct`: `can_drain = True`, `priority_tier = 1`, `reason = "daytime_drain"`.
    - Else: `can_drain = False`, `reason = "daytime_5h_protected"`.
  - Else:
    - `can_drain = True`, `priority_tier = 1`, `min_5h_floor_pct = HARD_MIN_PCT`, `reason = "daytime_drain_unprotected"`.

## 5. Pool Selection & Lease Contract

Candidate pools from `agy_pool_mode`:
- `"gemini"` -> `["gemini"]`
- `"claude"` -> `["claude"]`
- `"auto"` -> `["gemini", "claude"]`

Selection rules:
- **Immediate (`require_drain = False`, Tier 0):** Pick the first candidate with `can_run_immediate == True`. In `"auto"`, this prefers `gemini` and falls back to `claude` only when Gemini is below `HARD_MIN_PCT` (5%). If none are viable, lease is denied (`"all_pools_exhausted"`).
- **Manual one-shot drain (`drain_trigger_requested == "1"`):** Pick among viable (`can_run_immediate`) candidates maximizing `(weekly_surplus_pct, five_hour_pct or 100, gemini_first)`.
- **Scheduled drain (`require_drain = True`, Tier 1-2):** Pick among candidates with `can_drain == True` maximizing `(priority_tier, weekly_surplus_pct, gemini_first)`. Priority order is:
  1. `last_night_sprint` (`3`)
  2. `weekly_anchor_start` (`2`)
  3. Regular `night_drain` / `daytime_drain` / `daytime_drain_unprotected` (`1`)
  4. Tie-breaker: higher `weekly_surplus_pct`, then `gemini` before `claude`.

`POST /api/lease/acquire` returns both `recommended_pool` and `recommended_model`, and persists `model` on the `active_lease` row (single-slot SQLite mutex per `agy-quota` instance).

## 6. Legacy `quota.db` Migration

On startup, `QuotaStore._init_schema()` runs an idempotent migration before seeding defaults (leaving legacy keys untouched for rollback safety):
- `agy_night_window`: seeded from legacy `agy_drain_window` (or inverted `agy_active_window`) if valid `HH:MM-HH:MM`.
- `agy_gemini_model`: seeded from legacy `agy_model` if it contains `"gemini"` (preserves `gemini-helium-high` on live Study Hub); otherwise seeded from `AGY_DEFAULT_GEMINI_MODEL` (sets `gemini-pro-orchestrator-neon` on live GitOps Evolver).
- `agy_claude_model`: seeded from legacy `agy_model` if it contains `"claude"`; otherwise `AGY_DEFAULT_CLAUDE_MODEL`.
- `agy_gemini_day_5h_reserve_pct` / `agy_claude_day_5h_reserve_pct`: copied from legacy `agy_daytime_5h_reserve_pct` when absent.
- `agy_pool_mode`: seeded as `"auto"` when absent.
- `active_lease.model`: added via `ALTER TABLE` if missing.

## 7. Agent Execution Triggers

### `study-hub` (`study-worker`, Account A via `agy-quota`)
Each job runs two headless `agy -p` calls (Pass 1 Generator + Pass 2 Anti-Balast Auditor). `POST /api/distill` only commits externally generated chat notes and never invokes `agy`.
1. Manual upload/prompt form (`POST /api/jobs`) -- `immediate` (Tier 0) or `drain` (Tier 1).
2. Diff rework (`POST /api/diffs/{id}/rework`) -- `immediate`.
3. Manual note audit (`POST /api/review/trigger`) -- `immediate` in UI (API supports `drain`).
4. Job retry (`POST /api/jobs/{id}/retry`) -- promotes failed/`paused_quota` job to `immediate`.
5. Manual drain trigger (`POST /api/queue/trigger-drain`) -- promotes queued drain/`paused_quota` jobs to `immediate` and sets `drain_trigger_requested=1`.
6. Auto-revive (`revive_paused_quota_jobs`, every 5s) -- requeues `paused_quota` once reset elapses or 15 min cooldown passes with >= 5% headroom.
7. Startup orphan recovery (`recover_orphaned_jobs`) -- requeues interrupted `running` jobs (excluding `chat_distill`, max 2 retries).
8. Autonomous idle Priority 1 (`auto_inbox`, Tier 2, `drain`) -- unprocessed file in `00_Inbox/` when queue empty, `auto_idle_enabled=1`, and `can_drain=True`.
9. Autonomous idle Priority 2 (`auto_note_audit`, Tier 2, `drain`) -- untouched note/section in `active_subjects` (`allow_stale_recheck=True` only during `is_last_night_sprint`).
10. Optional API fallback (`allow_api_fallback=True`) -- switches to `gemini-api` / `claude-api` on `QuotaOrAuthError` inside `run_job`.

### `gitops-evolver` (`evolver-worker`, Account B via `agy-quota-evolver`)
Each job runs one headless `agy -p` call inside `/work/dev-sandboxes/`.
1. Manual proposal trigger (`POST /api/proposals/trigger`) -- `immediate` (Tier 0) or `drain` (Tier 3/drain).
2. Proposal rework (`POST /api/proposals/{id}/rework`) -- `immediate`.
3. Job retry (`POST /api/jobs/{id}/retry`) -- promotes failed/`paused_quota` job to `immediate`.
4. Auto-revive (`revive_paused_quota_jobs`, every 15s) -- requeues `paused_quota` once reset elapses or 15 min cooldown passes with >= 5% headroom on both 5h and weekly.
5. Startup orphan recovery (`recover_orphaned_jobs`) -- requeues interrupted `running` jobs (max 2 retries).
6. Autonomous evolution (`auto_system_improve`, `drain`) -- when queue empty, `sandbox_enabled=1`, open proposals `< sandbox_max_pending`, `sandbox_cooldown_hours` elapsed, and `agy-quota-evolver` reports `can_drain=True`. (Timing is controlled solely by `agy-quota-evolver`; duplicate `sandbox_window` is removed.)
