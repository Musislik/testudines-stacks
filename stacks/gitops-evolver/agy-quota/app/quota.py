"""Simplified two-layer per-pool Antigravity (agy) quota controller."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

PRAGUE_TZ = ZoneInfo("Europe/Prague")
HARD_MIN_PCT = 5
DEFAULT_NIGHT_WINDOW = "22:00-07:00"
DEFAULT_GEMINI_MODEL = "gemini-helium-high"
DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-5-high"
VALID_POOL_MODES = ("auto", "gemini", "claude")

AVAILABLE_MODELS: dict[str, list[str]] = {
    "gemini": [
        "gemini-helium-medium",
        "gemini-helium-high",
        "gemini-helium-xhigh",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-carbon-high",
    ],
    "claude": [
        "claude-sonnet-5-5-medium",
        "claude-sonnet-5-5-high",
        "claude-opus-5-5-medium",
        "claude-opus-5-5-high",
    ],
}

_WINDOW_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")


def _as_bool(raw: Any, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _as_int(raw: Any, default: int, lo: int = 0, hi: int = 100) -> int:
    try:
        val = int(float(str(raw).strip()))
        return max(lo, min(hi, val))
    except (TypeError, ValueError):
        return default


def _as_float(raw: Any, default: float, lo: float = 0.0, hi: float = 100.0) -> float:
    try:
        val = float(str(raw).strip())
        return max(lo, min(hi, val))
    except (TypeError, ValueError):
        return default


def ensure_prague_dt(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(PRAGUE_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=PRAGUE_TZ)
    return now.astimezone(PRAGUE_TZ)


def parse_hhmm(value: str) -> time | None:
    m = _HHMM_RE.match(value or "")
    if not m:
        return None
    h, minute = int(m.group(1)), int(m.group(2))
    if h < 0 or h > 23 or minute < 0 or minute > 59:
        return None
    return time(h, minute)


def parse_window_endpoints(window_str: str) -> tuple[time, time] | None:
    m = _WINDOW_RE.match(window_str or "")
    if not m:
        return None
    sh, sm, eh, em = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    if sh < 0 or sh > 23 or sm < 0 or sm > 59 or eh < 0 or eh > 23 or em < 0 or em > 59:
        return None
    return time(sh, sm), time(eh, em)


def normalize_anchor_time(value: str) -> str:
    text = (value or "").strip().lower()
    if not text:
        return ""
    if text == "off":
        return "off"
    parsed = parse_hhmm(text)
    if parsed is None:
        return ""
    return f"{parsed.hour:02d}:{parsed.minute:02d}"


def invert_time_window(win: str) -> str | None:
    """Invert HH:MM-HH:MM window endpoints (e.g. 08:00-22:00 -> 22:00-08:00)."""
    pts = parse_window_endpoints(win)
    if pts is None:
        return None
    start, end = pts
    return f"{end.hour:02d}:{end.minute:02d}-{start.hour:02d}:{start.minute:02d}"


def parse_iso_utc(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_within_time_window(window_str: str, now: datetime | None = None) -> bool:
    """Return True if local time falls inside HH:MM-HH:MM (supports overnight wrap)."""
    pts = parse_window_endpoints(window_str)
    if pts is None:
        return False
    start, end = pts
    current = ensure_prague_dt(now).time().replace(second=0, microsecond=0)
    if start == end:
        return True
    if start < end:
        return start <= current < end
    return current >= start or current < end


def _local_dt(d: date, t: time) -> datetime:
    return datetime(d.year, d.month, d.day, t.hour, t.minute, tzinfo=PRAGUE_TZ)


def get_night_interval(night_window: str, local_now: datetime) -> tuple[bool, datetime, datetime]:
    """Return (in_night, night_start_dt, night_end_dt) in Europe/Prague."""
    pts = parse_window_endpoints(night_window) or parse_window_endpoints(DEFAULT_NIGHT_WINDOW)
    assert pts is not None
    start_t, end_t = pts
    today = local_now.date()
    current_t = local_now.time().replace(second=0, microsecond=0)

    if start_t == end_t:
        start_dt = _local_dt(today, start_t)
        return True, start_dt, _local_dt(today + timedelta(days=1), end_t)

    if start_t < end_t:
        if start_t <= current_t < end_t:
            return True, _local_dt(today, start_t), _local_dt(today, end_t)
        if current_t < start_t:
            return False, _local_dt(today, start_t), _local_dt(today, end_t)
        tomorrow = today + timedelta(days=1)
        return False, _local_dt(tomorrow, start_t), _local_dt(tomorrow, end_t)

    # Overnight wrap (e.g. 22:00-07:00).
    if current_t >= start_t:
        return True, _local_dt(today, start_t), _local_dt(today + timedelta(days=1), end_t)
    if current_t < end_t:
        return True, _local_dt(today - timedelta(days=1), start_t), _local_dt(today, end_t)
    return False, _local_dt(today, start_t), _local_dt(today + timedelta(days=1), end_t)


def compute_anchor_window(
    anchor_setting: str,
    night_start: datetime,
    night_end: datetime,
    local_now: datetime,
) -> tuple[str, datetime, datetime] | None:
    """Compute (target_hhmm, window_start, window_end) for starting an inactive 7-day window."""
    raw = (anchor_setting or "").strip().lower()
    if raw == "off":
        return None

    parsed = parse_hhmm(raw) if raw else None
    if parsed is None:
        # Default: midpoint of the configured night window (DST-safe via UTC arithmetic).
        ns_utc = night_start.astimezone(timezone.utc)
        ne_utc = night_end.astimezone(timezone.utc)
        mid = (ns_utc + (ne_utc - ns_utc) / 2).astimezone(PRAGUE_TZ)
        return mid.strftime("%H:%M"), mid, night_end

    hhmm = f"{parsed.hour:02d}:{parsed.minute:02d}"
    for day in (night_start.date(), night_end.date()):
        cand = _local_dt(day, parsed)
        if night_start <= cand < night_end:
            return hhmm, cand, night_end

    # Explicit anchor outside night_window: allow a 2-hour window starting at target HH:MM.
    yesterday_cand = _local_dt(local_now.date() - timedelta(days=1), parsed)
    if yesterday_cand <= local_now < yesterday_cand + timedelta(hours=2):
        return hhmm, yesterday_cand, yesterday_cand + timedelta(hours=2)
    today_cand = _local_dt(local_now.date(), parsed)
    return hhmm, today_cand, today_cand + timedelta(hours=2)


@dataclass
class PoolConfig:
    """Independent quota and model policy for a single agy model pool."""

    model: str
    day_protect_5h: bool = True
    day_5h_reserve_pct: int = 30
    night_drain_enabled: bool = True
    weekly_pct_per_day: float = 20.0
    weekly_anchor_time: str = ""


@dataclass
class QuotaConfig:
    """Per-account agy quota configuration with fully separated Gemini and Claude pools."""

    night_window: str = DEFAULT_NIGHT_WINDOW
    pool_mode: str = "auto"
    gemini: PoolConfig = field(default_factory=lambda: PoolConfig(model=DEFAULT_GEMINI_MODEL))
    claude: PoolConfig = field(default_factory=lambda: PoolConfig(model=DEFAULT_CLAUDE_MODEL))

    @classmethod
    def from_settings(
        cls,
        settings: dict[str, Any],
        *,
        default_gemini_model: str = DEFAULT_GEMINI_MODEL,
        default_claude_model: str = DEFAULT_CLAUDE_MODEL,
    ) -> "QuotaConfig":
        night_win = str(settings.get("agy_night_window") or "").strip()
        if parse_window_endpoints(night_win) is None:
            night_win = str(settings.get("agy_drain_window") or "").strip()
        if parse_window_endpoints(night_win) is None:
            night_win = invert_time_window(str(settings.get("agy_active_window") or "")) or DEFAULT_NIGHT_WINDOW

        mode = str(settings.get("agy_pool_mode") or "auto").strip().lower()
        if mode not in VALID_POOL_MODES:
            mode = "auto"

        def _pool_cfg(pool: str, fallback_model: str) -> PoolConfig:
            model = str(settings.get(f"agy_{pool}_model") or "").strip() or fallback_model
            return PoolConfig(
                model=model,
                day_protect_5h=_as_bool(settings.get(f"agy_{pool}_day_protect_5h"), True),
                day_5h_reserve_pct=_as_int(settings.get(f"agy_{pool}_day_5h_reserve_pct"), 30, 0, 100),
                night_drain_enabled=_as_bool(settings.get(f"agy_{pool}_night_drain_enabled"), True),
                weekly_pct_per_day=_as_float(settings.get(f"agy_{pool}_weekly_pct_per_day"), 20.0, 0.0, 100.0),
                weekly_anchor_time=normalize_anchor_time(str(settings.get(f"agy_{pool}_weekly_anchor_time") or "")),
            )

        return cls(
            night_window=night_win,
            pool_mode=mode,
            gemini=_pool_cfg("gemini", default_gemini_model),
            claude=_pool_cfg("claude", default_claude_model),
        )


@dataclass
class PoolEvaluation:
    """Computed 2-layer quota verdict for a single pool (gemini or claude)."""

    pool: str
    model: str
    has_telemetry: bool
    weekly_pct: int | None
    weekly_reset: str
    is_weekly_active: bool
    hours_to_weekly_reset: float
    five_hour_pct: int | None
    five_hour_reset: str
    is_5h_active: bool
    hours_to_5h_reset: float
    weekly_reserve_pct: float
    effective_weekly_reserve_pct: float
    weekly_surplus_pct: float
    min_5h_floor_pct: int
    can_run_immediate: bool
    can_drain: bool
    is_last_night_sprint: bool
    is_weekly_anchor: bool
    anchor_target_hhmm: str
    priority_tier: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for key in (
            "hours_to_weekly_reset",
            "hours_to_5h_reset",
            "weekly_reserve_pct",
            "effective_weekly_reserve_pct",
            "weekly_surplus_pct",
        ):
            d[key] = round(float(d[key]), 2)
        return d


@dataclass
class ScheduleDecision:
    """Top-level scheduling and model selection verdict across Gemini and Claude pools."""

    now_iso: str
    night_window: str
    in_night_window: bool
    pool_mode: str
    can_run_immediate: bool
    can_drain: bool
    recommended_immediate_pool: str
    recommended_immediate_model: str
    recommended_drain_pool: str
    recommended_drain_model: str
    reason: str
    is_last_night_sprint: bool
    is_weekly_anchor: bool
    pools: dict[str, PoolEvaluation] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "now_iso": self.now_iso,
            "night_window": self.night_window,
            "in_night_window": self.in_night_window,
            "pool_mode": self.pool_mode,
            "can_run_immediate": self.can_run_immediate,
            "can_drain": self.can_drain,
            "recommended_immediate_pool": self.recommended_immediate_pool,
            "recommended_immediate_model": self.recommended_immediate_model,
            "recommended_drain_pool": self.recommended_drain_pool,
            "recommended_drain_model": self.recommended_drain_model,
            "reason": self.reason,
            "is_last_night_sprint": self.is_last_night_sprint,
            "is_weekly_anchor": self.is_weekly_anchor,
            "pools": {k: v.to_dict() for k, v in self.pools.items()},
        }


def evaluate_pool_quota(
    pool: str,
    usage: dict[str, Any],
    cfg: QuotaConfig,
    now: datetime | None = None,
) -> PoolEvaluation:
    """Evaluate the 5-gate 2-layer quota rules for one pool."""
    local_now = ensure_prague_dt(now)
    utc_now = local_now.astimezone(timezone.utc)
    in_night, night_start, night_end = get_night_interval(cfg.night_window, local_now)
    p_cfg = cfg.gemini if pool == "gemini" else cfg.claude
    anchor_info = compute_anchor_window(p_cfg.weekly_anchor_time, night_start, night_end, local_now)
    anchor_hhmm = anchor_info[0] if anchor_info is not None else "off"

    wk_pct: int | None = usage.get(f"{pool}_weekly_pct")
    wk_reset_raw = str(usage.get(f"{pool}_weekly_reset") or "")
    h5_pct: int | None = usage.get(f"{pool}_5h_pct")
    h5_reset_raw = str(usage.get(f"{pool}_5h_reset") or "")

    has_telemetry = wk_pct is not None or h5_pct is not None
    if not has_telemetry:
        can_drain_offline = in_night and p_cfg.night_drain_enabled
        if in_night:
            reason = "offline_night_drain" if can_drain_offline else "offline_night_disabled"
        else:
            reason = "offline_day_protected"
        return PoolEvaluation(
            pool=pool,
            model=p_cfg.model,
            has_telemetry=False,
            weekly_pct=None,
            weekly_reset="",
            is_weekly_active=False,
            hours_to_weekly_reset=168.0,
            five_hour_pct=None,
            five_hour_reset="",
            is_5h_active=False,
            hours_to_5h_reset=0.0,
            weekly_reserve_pct=0.0,
            effective_weekly_reserve_pct=0.0,
            weekly_surplus_pct=0.0,
            min_5h_floor_pct=HARD_MIN_PCT if in_night else (p_cfg.day_5h_reserve_pct if p_cfg.day_protect_5h else HARD_MIN_PCT),
            can_run_immediate=True,
            can_drain=can_drain_offline,
            is_last_night_sprint=False,
            is_weekly_anchor=False,
            anchor_target_hhmm=anchor_hhmm,
            priority_tier=1 if can_drain_offline else 0,
            reason=reason,
        )

    eff_wk = int(wk_pct) if wk_pct is not None else 100
    eff_5h = int(h5_pct) if h5_pct is not None else 100

    wk_dt = parse_iso_utc(wk_reset_raw)
    is_weekly_active = wk_dt is not None and wk_dt > utc_now
    if is_weekly_active and wk_dt is not None:
        tau_w = max(0.0, min(168.0, (wk_dt - utc_now).total_seconds() / 3600.0))
    else:
        tau_w = 168.0

    h5_dt = parse_iso_utc(h5_reset_raw)
    is_5h_active = h5_dt is not None and h5_dt > utc_now
    tau_5h = min(5.0, (h5_dt - utc_now).total_seconds() / 3600.0) if (is_5h_active and h5_dt is not None) else 0.0

    weekly_reserve = min(100.0, p_cfg.weekly_pct_per_day * (tau_w / 24.0))
    weekly_surplus = float(eff_wk) - weekly_reserve

    def _result(
        *,
        can_run_immediate: bool = True,
        can_drain: bool = False,
        eff_reserve: float = weekly_reserve,
        surplus: float = weekly_surplus,
        min_5h_floor: int = HARD_MIN_PCT,
        is_sprint: bool = False,
        is_anchor: bool = False,
        priority: int = 0,
        reason: str,
    ) -> PoolEvaluation:
        return PoolEvaluation(
            pool=pool,
            model=p_cfg.model,
            has_telemetry=True,
            weekly_pct=wk_pct,
            weekly_reset=wk_reset_raw,
            is_weekly_active=is_weekly_active,
            hours_to_weekly_reset=tau_w,
            five_hour_pct=h5_pct,
            five_hour_reset=h5_reset_raw,
            is_5h_active=is_5h_active,
            hours_to_5h_reset=tau_5h,
            weekly_reserve_pct=weekly_reserve,
            effective_weekly_reserve_pct=eff_reserve,
            weekly_surplus_pct=surplus,
            min_5h_floor_pct=min_5h_floor,
            can_run_immediate=can_run_immediate,
            can_drain=can_drain,
            is_last_night_sprint=is_sprint,
            is_weekly_anchor=is_anchor,
            anchor_target_hhmm=anchor_hhmm,
            priority_tier=priority,
            reason=reason,
        )

    # Gate 1: Hard safety floor.
    if eff_wk < HARD_MIN_PCT or eff_5h < HARD_MIN_PCT:
        return _result(can_run_immediate=False, can_drain=False, min_5h_floor=HARD_MIN_PCT, reason="pool_exhausted")

    # Gate 2: Inactive 7-day window -> anchor start (real work only, no dummy pings).
    if not is_weekly_active and p_cfg.night_drain_enabled and anchor_info is not None:
        _, anchor_start, anchor_end = anchor_info
        if anchor_start <= local_now < anchor_end:
            return _result(
                can_drain=True,
                is_anchor=True,
                min_5h_floor=HARD_MIN_PCT,
                priority=2,
                reason="weekly_anchor_start",
            )
        return _result(can_drain=False, min_5h_floor=HARD_MIN_PCT, reason="waiting_for_weekly_anchor")

    # Gate 3: Last-night sprint when active weekly reset lands inside the current night window.
    if is_weekly_active and wk_dt is not None and in_night and p_cfg.night_drain_enabled:
        if wk_dt.astimezone(PRAGUE_TZ) <= night_end:
            return _result(
                can_drain=True,
                eff_reserve=0.0,
                surplus=float(eff_wk),
                min_5h_floor=HARD_MIN_PCT,
                is_sprint=True,
                priority=3,
                reason="last_night_sprint",
            )

    # Gate 4: Linear weekly user reserve guard (applies day and regular night).
    if weekly_surplus <= 0.0:
        return _result(
            can_drain=False,
            min_5h_floor=HARD_MIN_PCT if in_night else (p_cfg.day_5h_reserve_pct if p_cfg.day_protect_5h else HARD_MIN_PCT),
            reason="weekly_reserve_protected",
        )

    # Gate 5: Night vs. Day check when weekly surplus is positive.
    if in_night:
        if p_cfg.night_drain_enabled:
            return _result(can_drain=True, min_5h_floor=HARD_MIN_PCT, priority=1, reason="night_drain")
        return _result(can_drain=False, min_5h_floor=HARD_MIN_PCT, reason="night_drain_disabled")

    if p_cfg.day_protect_5h:
        floor_pct = p_cfg.day_5h_reserve_pct
        if eff_5h > floor_pct:
            return _result(can_drain=True, min_5h_floor=floor_pct, priority=1, reason="daytime_drain")
        return _result(can_drain=False, min_5h_floor=floor_pct, reason="daytime_5h_protected")

    return _result(can_drain=True, min_5h_floor=HARD_MIN_PCT, priority=1, reason="daytime_drain_unprotected")


def evaluate_agy_schedule(
    usage: dict[str, Any],
    settings: dict[str, Any],
    now: datetime | None = None,
    *,
    default_gemini_model: str = DEFAULT_GEMINI_MODEL,
    default_claude_model: str = DEFAULT_CLAUDE_MODEL,
) -> ScheduleDecision:
    """Evaluate Gemini and Claude pools and select optimal immediate and drain routing."""
    local_now = ensure_prague_dt(now)
    cfg = QuotaConfig.from_settings(
        settings,
        default_gemini_model=default_gemini_model,
        default_claude_model=default_claude_model,
    )
    in_night, _, _ = get_night_interval(cfg.night_window, local_now)

    pools = {
        "gemini": evaluate_pool_quota("gemini", usage, cfg, now=local_now),
        "claude": evaluate_pool_quota("claude", usage, cfg, now=local_now),
    }
    candidate_names = ["gemini"] if cfg.pool_mode == "gemini" else (["claude"] if cfg.pool_mode == "claude" else ["gemini", "claude"])
    candidates = [pools[name] for name in candidate_names]

    # Immediate routing: prefer Gemini in auto mode; fall back to Claude only if Gemini < HARD_MIN_PCT.
    imm_viable = [p for p in candidates if p.can_run_immediate]
    if imm_viable:
        imm_pick = imm_viable[0]
        can_imm = True
    else:
        imm_pick = candidates[0]
        can_imm = False

    # Manual one-shot drain trigger bypasses schedule guards while picking the healthiest viable pool.
    if _as_bool(settings.get("drain_trigger_requested"), False):
        if imm_viable:
            best = max(
                imm_viable,
                key=lambda p: (
                    p.weekly_surplus_pct,
                    p.five_hour_pct if p.five_hour_pct is not None else 100,
                    1 if p.pool == "gemini" else 0,
                ),
            )
            return ScheduleDecision(
                now_iso=local_now.isoformat(),
                night_window=cfg.night_window,
                in_night_window=in_night,
                pool_mode=cfg.pool_mode,
                can_run_immediate=can_imm,
                can_drain=True,
                recommended_immediate_pool=imm_pick.pool,
                recommended_immediate_model=imm_pick.model,
                recommended_drain_pool=best.pool,
                recommended_drain_model=best.model,
                reason="manual_drain_trigger",
                is_last_night_sprint=best.is_last_night_sprint,
                is_weekly_anchor=best.is_weekly_anchor,
                pools=pools,
            )
        return ScheduleDecision(
            now_iso=local_now.isoformat(),
            night_window=cfg.night_window,
            in_night_window=in_night,
            pool_mode=cfg.pool_mode,
            can_run_immediate=False,
            can_drain=False,
            recommended_immediate_pool=imm_pick.pool,
            recommended_immediate_model=imm_pick.model,
            recommended_drain_pool=imm_pick.pool,
            recommended_drain_model=imm_pick.model,
            reason="all_pools_exhausted",
            is_last_night_sprint=False,
            is_weekly_anchor=False,
            pools=pools,
        )

    drainable = [p for p in candidates if p.can_drain]
    if drainable:
        best = max(
            drainable,
            key=lambda p: (p.priority_tier, p.weekly_surplus_pct, 1 if p.pool == "gemini" else 0),
        )
        return ScheduleDecision(
            now_iso=local_now.isoformat(),
            night_window=cfg.night_window,
            in_night_window=in_night,
            pool_mode=cfg.pool_mode,
            can_run_immediate=can_imm,
            can_drain=True,
            recommended_immediate_pool=imm_pick.pool,
            recommended_immediate_model=imm_pick.model,
            recommended_drain_pool=best.pool,
            recommended_drain_model=best.model,
            reason=best.reason,
            is_last_night_sprint=best.is_last_night_sprint,
            is_weekly_anchor=best.is_weekly_anchor,
            pools=pools,
        )

    reasons = ", ".join(f"{p.pool}={p.reason}" for p in candidates)
    primary = candidates[0]
    return ScheduleDecision(
        now_iso=local_now.isoformat(),
        night_window=cfg.night_window,
        in_night_window=in_night,
        pool_mode=cfg.pool_mode,
        can_run_immediate=can_imm,
        can_drain=False,
        recommended_immediate_pool=imm_pick.pool,
        recommended_immediate_model=imm_pick.model,
        recommended_drain_pool=primary.pool,
        recommended_drain_model=primary.model,
        reason=reasons,
        is_last_night_sprint=False,
        is_weekly_anchor=False,
        pools=pools,
    )
