"""Two-horizon Antigravity (agy) quota controller with 5h reset anchoring and daytime reserves."""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

PRAGUE_TZ = ZoneInfo("Europe/Prague")
_WINDOW_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")

POOL_MODELS: dict[str, str] = {
    "gemini": "gemini-4-neon-high",
    "claude": "claude-sonnet-5-5-high",
}


def invert_time_window(win: str) -> str | None:
    """Invert HH:MM-HH:MM window endpoints (e.g. 08:00-22:00 -> 22:00-08:00)."""
    m = _WINDOW_RE.match(win or "")
    if not m:
        return None
    return f"{int(m.group(3)) % 24:02d}:{int(m.group(4)) % 60:02d}-{int(m.group(1)) % 24:02d}:{int(m.group(2)) % 60:02d}"


@dataclass
class QuotaConfig:
    """User-tunable constants controlling daytime availability vs. full credit drain."""

    active_window: str = "08:00-22:00"
    daytime_5h_reserve_pct: int = 30
    reset_5h_anchor: str = "09:00"
    anchor_idle_action: str = "review"  # 'review' | 'sandbox' | 'none'
    pre_reset_5h_minutes: int = 60
    pre_reset_5h_floor_pct: int = 15
    weekly_daily_reserve_pct: float = 7.0
    weekly_extra_buffer_days: float = 1.0
    weekly_burn_per_5h_pct: float = 22.0
    pre_reset_weekly_minutes: int = 120
    prefer_claude_conservation: bool = False

    @classmethod
    def from_settings(cls, settings: dict[str, str]) -> "QuotaConfig":
        def _int(key: str, default: int, lo: int = 0, hi: int = 1000) -> int:
            raw = settings.get(key, "")
            try:
                val = int(float(str(raw).strip()))
                return max(lo, min(hi, val))
            except (TypeError, ValueError):
                return default

        def _float(key: str, default: float, lo: float = 0.0, hi: float = 100.0) -> float:
            raw = settings.get(key, "")
            try:
                val = float(str(raw).strip())
                return max(lo, min(hi, val))
            except (TypeError, ValueError):
                return default

        active_win = (settings.get("agy_active_window") or "").strip()
        if not active_win:
            # Derive active daytime window by inverting legacy agy_drain_window (e.g. 22:00-07:00 -> 07:00-22:00).
            active_win = invert_time_window(settings.get("agy_drain_window") or "") or "08:00-22:00"

        anchor_action = (settings.get("agy_5h_anchor_idle_action") or "review").strip().lower()
        if anchor_action not in {"review", "sandbox", "none"}:
            anchor_action = "review"

        return cls(
            active_window=active_win,
            daytime_5h_reserve_pct=_int("agy_daytime_5h_reserve_pct", 30, 0, 95),
            reset_5h_anchor=(settings.get("agy_5h_reset_anchor") if "agy_5h_reset_anchor" in settings else "09:00").strip(),
            anchor_idle_action=anchor_action,
            pre_reset_5h_minutes=_int("agy_pre_reset_5h_minutes", 60, 0, 290),
            pre_reset_5h_floor_pct=_int("agy_pre_reset_5h_floor_pct", 15, 0, 95),
            weekly_daily_reserve_pct=_float("agy_weekly_daily_reserve_pct", 7.0, 0.0, 30.0),
            weekly_extra_buffer_days=_float("agy_weekly_extra_buffer_days", 1.0, 0.0, 5.0),
            weekly_burn_per_5h_pct=_float("agy_weekly_burn_per_5h_pct", 22.0, 2.0, 100.0),
            pre_reset_weekly_minutes=_int("agy_pre_reset_weekly_minutes", 120, 0, 1440),
            prefer_claude_conservation=settings.get("agy_conserve_claude", "0") == "1",
        )


@dataclass
class PoolEvaluation:
    """Computed drain/reserve telemetry for a single model pool (gemini or claude)."""

    pool: str
    model: str
    has_telemetry: bool
    weekly_pct: int | None
    weekly_reset: str
    hours_to_weekly_reset: float
    five_hour_pct: int | None
    five_hour_reset: str
    is_5h_active: bool
    hours_to_5h_reset: float
    remaining_5h_windows: float
    user_linear_reserve_pct: float
    effective_weekly_reserve_pct: float
    weekly_surplus_pct: float
    required_burn_per_5h_pct: float
    min_5h_floor_pct: int
    can_run_immediate: bool
    can_drain: bool
    reason: str
    urgency_score: float

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for k in (
            "hours_to_weekly_reset",
            "hours_to_5h_reset",
            "remaining_5h_windows",
            "user_linear_reserve_pct",
            "effective_weekly_reserve_pct",
            "weekly_surplus_pct",
            "required_burn_per_5h_pct",
            "urgency_score",
        ):
            d[k] = round(float(d[k]), 2)
        return d


@dataclass
class ScheduleDecision:
    """Top-level scheduling verdict across both Gemini and Claude quota pools."""

    now_iso: str
    in_active_window: bool
    can_drain: bool
    recommended_drain_pool: str
    recommended_drain_model: str
    recommended_immediate_model: str
    reason: str
    is_anchor_trigger: bool
    pools: dict[str, PoolEvaluation] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "now_iso": self.now_iso,
            "in_active_window": self.in_active_window,
            "can_drain": self.can_drain,
            "recommended_drain_pool": self.recommended_drain_pool,
            "recommended_drain_model": self.recommended_drain_model,
            "recommended_immediate_model": self.recommended_immediate_model,
            "reason": self.reason,
            "is_anchor_trigger": self.is_anchor_trigger,
            "pools": {k: v.to_dict() for k, v in self.pools.items()},
        }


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
    m = _WINDOW_RE.match(window_str or "")
    if not m:
        return False
    start = time(int(m.group(1)) % 24, int(m.group(2)) % 60)
    end = time(int(m.group(3)) % 24, int(m.group(4)) % 60)
    current = ensure_prague_dt(now).time().replace(second=0, microsecond=0)
    if start == end:
        return True
    if start < end:
        return start <= current < end
    return current >= start or current < end


def hours_until_next_hhmm(target_hhmm: str, now: datetime | None = None) -> float | None:
    """Return hours in (0, 24] from `now` until the next occurrence of local HH:MM."""
    t_obj = parse_hhmm(target_hhmm)
    if t_obj is None:
        return None
    local_now = ensure_prague_dt(now)
    candidate = local_now.replace(hour=t_obj.hour, minute=t_obj.minute, second=0, microsecond=0)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    diff_h = (candidate - local_now).total_seconds() / 3600.0
    return diff_h if diff_h > 0 else 24.0


def hours_until_active_start(active_window: str, now: datetime | None = None) -> float | None:
    """Return hours until the start of `active_window` (0.0 if already inside active_window)."""
    m = _WINDOW_RE.match(active_window or "")
    if not m:
        return None
    if is_within_time_window(active_window, now=now):
        return 0.0
    start_str = f"{int(m.group(1)) % 24:02d}:{int(m.group(2)) % 60:02d}"
    return hours_until_next_hhmm(start_str, now=now)


def compute_remaining_5h_windows(
    *,
    hours_to_weekly_reset: float,
    is_5h_active: bool,
    hours_to_5h_reset: float,
    five_hour_pct: int,
    full_bucket_exec_hours: float = 1.5,
) -> float:
    """
    Compute physically usable 5-hour quota buckets remaining before Weekly Reset.
    Accounts for both the discrete 5-hour reset period and ~1.5h needed to burn a full 100% bucket.
    """
    tau_w = max(0.0, float(hours_to_weekly_reset))
    if tau_w <= 0.0:
        return 0.0

    exec_h = max(0.25, float(full_bucket_exec_hours))
    if is_5h_active and hours_to_5h_reset > 0.0:
        current_usable = min(max(0.0, five_hour_pct) / 100.0, tau_w / exec_h)
        tau_after = max(0.0, tau_w - hours_to_5h_reset)
        full_cycles = math.floor(tau_after / 5.0)
        rem_hours = tau_after - (full_cycles * 5.0)
        partial = min(1.0, rem_hours / exec_h)
        return current_usable + full_cycles + partial

    full_cycles = math.floor(tau_w / 5.0)
    rem_hours = tau_w - (full_cycles * 5.0)
    partial = min(1.0, rem_hours / exec_h)
    return full_cycles + partial


def _is_aligned_with_anchor_reset(
    reset_utc: datetime | None,
    anchor_hhmm: str,
    tolerance_minutes: float = 35.0,
) -> bool:
    """Return True if an active 5h window's reset lands near the configured morning anchor HH:MM."""
    if reset_utc is None:
        return False
    t_obj = parse_hhmm(anchor_hhmm)
    if t_obj is None:
        return False
    local_reset = reset_utc.astimezone(PRAGUE_TZ)
    anchor_same_day = local_reset.replace(hour=t_obj.hour, minute=t_obj.minute, second=0, microsecond=0)
    delta_min = abs((local_reset - anchor_same_day).total_seconds()) / 60.0
    return delta_min <= tolerance_minutes


def evaluate_pool_quota(
    pool: str,
    usage: dict[str, Any],
    cfg: QuotaConfig,
    now: datetime | None = None,
) -> PoolEvaluation:
    """Evaluate reserve curves, 5h window countdown, morning anchor, and drain eligibility for one pool."""
    local_now = ensure_prague_dt(now)
    utc_now = local_now.astimezone(timezone.utc)
    in_active = is_within_time_window(cfg.active_window, now=local_now)
    model = POOL_MODELS.get(pool, "gemini-4-neon-high")

    wk_pct: int | None = usage.get(f"{pool}_weekly_pct")
    wk_reset_raw: str = str(usage.get(f"{pool}_weekly_reset") or "")
    h5_pct: int | None = usage.get(f"{pool}_5h_pct")
    h5_reset_raw: str = str(usage.get(f"{pool}_5h_reset") or "")

    has_telemetry = wk_pct is not None or h5_pct is not None
    if not has_telemetry:
        # Offline / unauthenticated fallback: respect daytime active window.
        can_drain_fallback = not in_active
        return PoolEvaluation(
            pool=pool,
            model=model,
            has_telemetry=False,
            weekly_pct=None,
            weekly_reset="",
            hours_to_weekly_reset=168.0,
            five_hour_pct=None,
            five_hour_reset="",
            is_5h_active=False,
            hours_to_5h_reset=0.0,
            remaining_5h_windows=33.6,
            user_linear_reserve_pct=0.0,
            effective_weekly_reserve_pct=0.0,
            weekly_surplus_pct=0.0,
            required_burn_per_5h_pct=0.0,
            min_5h_floor_pct=cfg.daytime_5h_reserve_pct if in_active else 0,
            can_run_immediate=True,
            can_drain=can_drain_fallback,
            reason="offline_off_hours" if can_drain_fallback else "offline_active_hours_protected",
            urgency_score=10.0 if can_drain_fallback else 0.0,
        )

    eff_wk = int(wk_pct) if wk_pct is not None else 100
    eff_5h = int(h5_pct) if h5_pct is not None else 100

    wk_dt = parse_iso_utc(wk_reset_raw)
    if wk_dt is not None:
        tau_w = max(0.0, min(168.0, (wk_dt - utc_now).total_seconds() / 3600.0))
    else:
        tau_w = 168.0

    h5_dt = parse_iso_utc(h5_reset_raw)
    if h5_dt is not None and h5_dt > utc_now:
        is_5h_active = True
        tau_5h = min(5.0, (h5_dt - utc_now).total_seconds() / 3600.0)
    else:
        is_5h_active = False
        tau_5h = 0.0

    rem_5h_windows = compute_remaining_5h_windows(
        hours_to_weekly_reset=tau_w,
        is_5h_active=is_5h_active,
        hours_to_5h_reset=tau_5h,
        five_hour_pct=eff_5h,
    )

    # 1. Linear user reserve + constant extra-day safety buffer (user work comes first).
    days_left = tau_w / 24.0
    user_linear_reserve = min(
        100.0,
        cfg.weekly_daily_reserve_pct * (days_left + cfg.weekly_extra_buffer_days),
    )

    # 2. 5h-window burn-down ceiling: never hold more reserve than remaining 5h windows can physically burn.
    sprint_wk_hours = cfg.pre_reset_weekly_minutes / 60.0
    if wk_dt is not None and tau_w <= sprint_wk_hours:
        eff_weekly_reserve = 0.0
    elif wk_dt is not None:
        max_future_burn = max(0.0, rem_5h_windows - 0.8) * cfg.weekly_burn_per_5h_pct
        eff_weekly_reserve = min(user_linear_reserve, max_future_burn)
    else:
        eff_weekly_reserve = user_linear_reserve

    weekly_surplus = float(eff_wk) - eff_weekly_reserve
    req_burn_per_5h = float(eff_wk) / max(0.25, rem_5h_windows) if wk_dt is not None else 0.0

    can_run_immediate = eff_wk >= 2 and eff_5h >= 2
    if not can_run_immediate:
        return PoolEvaluation(
            pool=pool,
            model=model,
            has_telemetry=True,
            weekly_pct=wk_pct,
            weekly_reset=wk_reset_raw,
            hours_to_weekly_reset=tau_w,
            five_hour_pct=h5_pct,
            five_hour_reset=h5_reset_raw,
            is_5h_active=is_5h_active,
            hours_to_5h_reset=tau_5h,
            remaining_5h_windows=rem_5h_windows,
            user_linear_reserve_pct=user_linear_reserve,
            effective_weekly_reserve_pct=eff_weekly_reserve,
            weekly_surplus_pct=weekly_surplus,
            required_burn_per_5h_pct=req_burn_per_5h,
            min_5h_floor_pct=100,
            can_run_immediate=False,
            can_drain=False,
            reason="pool_exhausted",
            urgency_score=0.0,
        )

    # Optional Claude conservation policy: reserve Claude for interactive work unless <=24h to its weekly reset.
    if pool == "claude" and cfg.prefer_claude_conservation and (wk_dt is None or tau_w > 24.0):
        return PoolEvaluation(
            pool=pool,
            model=model,
            has_telemetry=True,
            weekly_pct=wk_pct,
            weekly_reset=wk_reset_raw,
            hours_to_weekly_reset=tau_w,
            five_hour_pct=h5_pct,
            five_hour_reset=h5_reset_raw,
            is_5h_active=is_5h_active,
            hours_to_5h_reset=tau_5h,
            remaining_5h_windows=rem_5h_windows,
            user_linear_reserve_pct=user_linear_reserve,
            effective_weekly_reserve_pct=eff_weekly_reserve,
            weekly_surplus_pct=weekly_surplus,
            required_burn_per_5h_pct=req_burn_per_5h,
            min_5h_floor_pct=100,
            can_run_immediate=True,
            can_drain=False,
            reason="claude_conserved_for_user",
            urgency_score=0.0,
        )

    # Gate A: Final Weekly Pre-Reset Sprint (drain down to 0% even during daytime).
    if wk_dt is not None and tau_w <= sprint_wk_hours and eff_wk > 0:
        return PoolEvaluation(
            pool=pool,
            model=model,
            has_telemetry=True,
            weekly_pct=wk_pct,
            weekly_reset=wk_reset_raw,
            hours_to_weekly_reset=tau_w,
            five_hour_pct=h5_pct,
            five_hour_reset=h5_reset_raw,
            is_5h_active=is_5h_active,
            hours_to_5h_reset=tau_5h,
            remaining_5h_windows=rem_5h_windows,
            user_linear_reserve_pct=user_linear_reserve,
            effective_weekly_reserve_pct=0.0,
            weekly_surplus_pct=float(eff_wk),
            required_burn_per_5h_pct=req_burn_per_5h,
            min_5h_floor_pct=0,
            can_run_immediate=True,
            can_drain=True,
            reason="weekly_pre_reset_sprint",
            urgency_score=1000.0 + float(eff_wk),
        )

    # Gate B: Weekly reserve guard (never eat into linear + extra-day user reserve).
    if weekly_surplus <= 0.5:
        return PoolEvaluation(
            pool=pool,
            model=model,
            has_telemetry=True,
            weekly_pct=wk_pct,
            weekly_reset=wk_reset_raw,
            hours_to_weekly_reset=tau_w,
            five_hour_pct=h5_pct,
            five_hour_reset=h5_reset_raw,
            is_5h_active=is_5h_active,
            hours_to_5h_reset=tau_5h,
            remaining_5h_windows=rem_5h_windows,
            user_linear_reserve_pct=user_linear_reserve,
            effective_weekly_reserve_pct=eff_weekly_reserve,
            weekly_surplus_pct=weekly_surplus,
            required_burn_per_5h_pct=req_burn_per_5h,
            min_5h_floor_pct=100,
            can_run_immediate=True,
            can_drain=False,
            reason="weekly_reserve_protected",
            urgency_score=0.0,
        )

    # Gate C: Multi-5h-window burn pacing catch-up!
    # If remaining weekly quota requires burning >= 65% of every remaining 5h window's capacity,
    # we must also utilize daytime 5h windows (keeping daytime reserve unless saturation > 85%).
    burn_ratio = req_burn_per_5h / max(1.0, cfg.weekly_burn_per_5h_pct)
    is_multi_window_catchup = wk_dt is not None and burn_ratio >= 0.65
    if is_multi_window_catchup:
        if burn_ratio >= 0.90:
            catchup_floor = min(10, cfg.pre_reset_5h_floor_pct)
        else:
            catchup_floor = cfg.daytime_5h_reserve_pct if in_active else 5
        can_catchup = eff_5h > catchup_floor
        return PoolEvaluation(
            pool=pool,
            model=model,
            has_telemetry=True,
            weekly_pct=wk_pct,
            weekly_reset=wk_reset_raw,
            hours_to_weekly_reset=tau_w,
            five_hour_pct=h5_pct,
            five_hour_reset=h5_reset_raw,
            is_5h_active=is_5h_active,
            hours_to_5h_reset=tau_5h,
            remaining_5h_windows=rem_5h_windows,
            user_linear_reserve_pct=user_linear_reserve,
            effective_weekly_reserve_pct=eff_weekly_reserve,
            weekly_surplus_pct=weekly_surplus,
            required_burn_per_5h_pct=req_burn_per_5h,
            min_5h_floor_pct=catchup_floor,
            can_run_immediate=True,
            can_drain=can_catchup,
            reason="multi_5h_window_catchup" if can_catchup else "catchup_5h_floor_reached",
            urgency_score=(800.0 + burn_ratio * 100.0) if can_catchup else 0.0,
        )

    # Gate D: Daytime active hours (protect availability EXCEPT 1h before a non-anchored 5h reset).
    if in_active:
        pre_5h_hours = cfg.pre_reset_5h_minutes / 60.0
        is_anchor_window = _is_aligned_with_anchor_reset(h5_dt, cfg.reset_5h_anchor)
        if is_5h_active and tau_5h <= pre_5h_hours:
            # Preserve the anchored morning 30% cushion (e.g. 08:00-09:00); use pre_reset_5h_floor_pct on regular daytime windows.
            floor_pct = cfg.daytime_5h_reserve_pct if is_anchor_window else cfg.pre_reset_5h_floor_pct
            if eff_5h > floor_pct:
                return PoolEvaluation(
                    pool=pool,
                    model=model,
                    has_telemetry=True,
                    weekly_pct=wk_pct,
                    weekly_reset=wk_reset_raw,
                    hours_to_weekly_reset=tau_w,
                    five_hour_pct=h5_pct,
                    five_hour_reset=h5_reset_raw,
                    is_5h_active=True,
                    hours_to_5h_reset=tau_5h,
                    remaining_5h_windows=rem_5h_windows,
                    user_linear_reserve_pct=user_linear_reserve,
                    effective_weekly_reserve_pct=eff_weekly_reserve,
                    weekly_surplus_pct=weekly_surplus,
                    required_burn_per_5h_pct=req_burn_per_5h,
                    min_5h_floor_pct=floor_pct,
                    can_run_immediate=True,
                    can_drain=True,
                    reason="daytime_5h_pre_reset",
                    urgency_score=500.0 + (pre_5h_hours - tau_5h) * 60.0 + weekly_surplus,
                )
            return PoolEvaluation(
                pool=pool,
                model=model,
                has_telemetry=True,
                weekly_pct=wk_pct,
                weekly_reset=wk_reset_raw,
                hours_to_weekly_reset=tau_w,
                five_hour_pct=h5_pct,
                five_hour_reset=h5_reset_raw,
                is_5h_active=True,
                hours_to_5h_reset=tau_5h,
                remaining_5h_windows=rem_5h_windows,
                user_linear_reserve_pct=user_linear_reserve,
                effective_weekly_reserve_pct=eff_weekly_reserve,
                weekly_surplus_pct=weekly_surplus,
                required_burn_per_5h_pct=req_burn_per_5h,
                min_5h_floor_pct=floor_pct,
                can_run_immediate=True,
                can_drain=False,
                reason="daytime_5h_floor_reached",
                urgency_score=0.0,
            )

        return PoolEvaluation(
            pool=pool,
            model=model,
            has_telemetry=True,
            weekly_pct=wk_pct,
            weekly_reset=wk_reset_raw,
            hours_to_weekly_reset=tau_w,
            five_hour_pct=h5_pct,
            five_hour_reset=h5_reset_raw,
            is_5h_active=is_5h_active,
            hours_to_5h_reset=tau_5h,
            remaining_5h_windows=rem_5h_windows,
            user_linear_reserve_pct=user_linear_reserve,
            effective_weekly_reserve_pct=eff_weekly_reserve,
            weekly_surplus_pct=weekly_surplus,
            required_burn_per_5h_pct=req_burn_per_5h,
            min_5h_floor_pct=cfg.daytime_5h_reserve_pct,
            can_run_immediate=True,
            can_drain=False,
            reason="active_hours_protected",
            urgency_score=0.0,
        )

    # Gate E: Off-hours (nighttime) with Planned Morning 5h Reset Anchor (e.g. 09:00 -> start at 04:00, stop at 30%).
    h_to_anchor = hours_until_next_hhmm(cfg.reset_5h_anchor, now=local_now) if cfg.reset_5h_anchor else None
    h_to_day = hours_until_active_start(cfg.active_window, now=local_now)

    if h_to_anchor is not None:
        if not is_5h_active:
            # Quiet pre-anchor alignment phase: if starting a 5h window now would expire BEFORE anchor
            # and leave <5h to anchor (i.e. 5.05h < h_to_anchor < 9.85h), wait so we hit (anchor - 5h) cleanly!
            if 5.05 < h_to_anchor < 9.85:
                return PoolEvaluation(
                    pool=pool,
                    model=model,
                    has_telemetry=True,
                    weekly_pct=wk_pct,
                    weekly_reset=wk_reset_raw,
                    hours_to_weekly_reset=tau_w,
                    five_hour_pct=h5_pct,
                    five_hour_reset=h5_reset_raw,
                    is_5h_active=False,
                    hours_to_5h_reset=0.0,
                    remaining_5h_windows=rem_5h_windows,
                    user_linear_reserve_pct=user_linear_reserve,
                    effective_weekly_reserve_pct=eff_weekly_reserve,
                    weekly_surplus_pct=weekly_surplus,
                    required_burn_per_5h_pct=req_burn_per_5h,
                    min_5h_floor_pct=cfg.daytime_5h_reserve_pct,
                    can_run_immediate=True,
                    can_drain=False,
                    reason="waiting_for_5h_anchor",
                    urgency_score=0.0,
                )
            # Launch the anchored 5h window at (anchor - 5h) (e.g. 04:00 for 09:00 anchor), capping at daytime_5h_reserve_pct.
            if h_to_anchor <= 5.05:
                can_anchor = eff_5h > cfg.daytime_5h_reserve_pct
                return PoolEvaluation(
                    pool=pool,
                    model=model,
                    has_telemetry=True,
                    weekly_pct=wk_pct,
                    weekly_reset=wk_reset_raw,
                    hours_to_weekly_reset=tau_w,
                    five_hour_pct=h5_pct,
                    five_hour_reset=h5_reset_raw,
                    is_5h_active=False,
                    hours_to_5h_reset=0.0,
                    remaining_5h_windows=rem_5h_windows,
                    user_linear_reserve_pct=user_linear_reserve,
                    effective_weekly_reserve_pct=eff_weekly_reserve,
                    weekly_surplus_pct=weekly_surplus,
                    required_burn_per_5h_pct=req_burn_per_5h,
                    min_5h_floor_pct=cfg.daytime_5h_reserve_pct,
                    can_run_immediate=True,
                    can_drain=can_anchor,
                    reason="morning_5h_anchor" if can_anchor else "morning_5h_reserve_reached",
                    urgency_score=(400.0 + weekly_surplus) if can_anchor else 0.0,
                )
        else:
            # An active 5h window is already running during off-hours.
            # If its reset happens BEFORE the anchor launch time (i.e. tau_5h <= h_to_anchor - 4.75h), burn deeply to 5%.
            # Otherwise it overlaps the morning anchor/daytime handover -> preserve daytime_5h_reserve_pct!
            overlaps_morning = (tau_5h > (h_to_anchor - 4.75)) or (h_to_day is not None and tau_5h > h_to_day)
            floor_pct = cfg.daytime_5h_reserve_pct if overlaps_morning else 5
            can_off_drain = eff_5h > floor_pct
            reason_ok = "morning_5h_anchor_drain" if overlaps_morning else "off_hours_deep_drain"
            reason_stop = "morning_5h_reserve_reached" if overlaps_morning else "off_hours_5h_floor_reached"
            return PoolEvaluation(
                pool=pool,
                model=model,
                has_telemetry=True,
                weekly_pct=wk_pct,
                weekly_reset=wk_reset_raw,
                hours_to_weekly_reset=tau_w,
                five_hour_pct=h5_pct,
                five_hour_reset=h5_reset_raw,
                is_5h_active=True,
                hours_to_5h_reset=tau_5h,
                remaining_5h_windows=rem_5h_windows,
                user_linear_reserve_pct=user_linear_reserve,
                effective_weekly_reserve_pct=eff_weekly_reserve,
                weekly_surplus_pct=weekly_surplus,
                required_burn_per_5h_pct=req_burn_per_5h,
                min_5h_floor_pct=floor_pct,
                can_run_immediate=True,
                can_drain=can_off_drain,
                reason=reason_ok if can_off_drain else reason_stop,
                urgency_score=(300.0 + weekly_surplus) if can_off_drain else 0.0,
            )

    # Off-hours without morning anchor (or early night >= 10h before anchor):
    # Protect morning handover if starting/draining a window that extends into active daytime hours.
    projected_5h_tail = tau_5h if is_5h_active else 5.0
    overlaps_daytime = h_to_day is not None and projected_5h_tail > h_to_day
    floor_pct = cfg.daytime_5h_reserve_pct if overlaps_daytime else 5
    can_night_drain = eff_5h > floor_pct
    return PoolEvaluation(
        pool=pool,
        model=model,
        has_telemetry=True,
        weekly_pct=wk_pct,
        weekly_reset=wk_reset_raw,
        hours_to_weekly_reset=tau_w,
        five_hour_pct=h5_pct,
        five_hour_reset=h5_reset_raw,
        is_5h_active=is_5h_active,
        hours_to_5h_reset=tau_5h,
        remaining_5h_windows=rem_5h_windows,
        user_linear_reserve_pct=user_linear_reserve,
        effective_weekly_reserve_pct=eff_weekly_reserve,
        weekly_surplus_pct=weekly_surplus,
        required_burn_per_5h_pct=req_burn_per_5h,
        min_5h_floor_pct=floor_pct,
        can_run_immediate=True,
        can_drain=can_night_drain,
        reason="off_hours_drain" if can_night_drain else "morning_handover_reserve_reached",
        urgency_score=(250.0 + weekly_surplus) if can_night_drain else 0.0,
    )


def _pinned_pool_from_model(requested_model: str) -> str | None:
    req = (requested_model or "").strip().lower()
    if not req or req == "auto":
        return None
    if "claude" in req or "gpt" in req:
        return "claude"
    if "gemini" in req:
        return "gemini"
    return None


def evaluate_agy_schedule(
    usage: dict[str, Any],
    settings: dict[str, str],
    now: datetime | None = None,
) -> ScheduleDecision:
    """Evaluate both Gemini and Claude pools and pick optimal drain/immediate routing."""
    local_now = ensure_prague_dt(now)
    cfg = QuotaConfig.from_settings(settings)
    in_active = is_within_time_window(cfg.active_window, now=local_now)
    requested_model = (settings.get("agy_model") or "auto").strip()
    pinned_pool = _pinned_pool_from_model(requested_model)

    pools = {
        "gemini": evaluate_pool_quota("gemini", usage, cfg, now=local_now),
        "claude": evaluate_pool_quota("claude", usage, cfg, now=local_now),
    }

    # Immediate model selection (interactive/urgent jobs): prefer Gemini unless low (<5%) and Claude ok, or pinned.
    if pinned_pool:
        imm_model = requested_model
    else:
        g = pools["gemini"]
        c = pools["claude"]
        g_low = (g.five_hour_pct is not None and g.five_hour_pct < 5) or (
            g.weekly_pct is not None and g.weekly_pct < 5
        )
        c_ok = c.can_run_immediate and (c.five_hour_pct is None or c.five_hour_pct >= 5) and (
            c.weekly_pct is None or c.weekly_pct >= 5
        )
        imm_model = c.model if (g_low and c_ok) else g.model

    # Manual one-shot trigger overrides schedule guards while still picking the healthiest pool.
    if settings.get("drain_trigger_requested", "0") == "1":
        candidates = [pools[pinned_pool]] if pinned_pool else [pools["gemini"], pools["claude"]]
        viable = [p for p in candidates if p.can_run_immediate] or candidates
        best = max(viable, key=lambda p: (p.weekly_surplus_pct, p.five_hour_pct or 100))
        chosen_model = requested_model if pinned_pool else best.model
        return ScheduleDecision(
            now_iso=local_now.isoformat(),
            in_active_window=in_active,
            can_drain=True,
            recommended_drain_pool=best.pool,
            recommended_drain_model=chosen_model,
            recommended_immediate_model=imm_model,
            reason="manual_drain_trigger",
            is_anchor_trigger=False,
            pools=pools,
        )

    candidate_pools = [pools[pinned_pool]] if pinned_pool else [pools["gemini"], pools["claude"]]
    drainable = [p for p in candidate_pools if p.can_drain]

    if drainable:
        best = max(drainable, key=lambda p: p.urgency_score)
        chosen_model = requested_model if pinned_pool else best.model
        return ScheduleDecision(
            now_iso=local_now.isoformat(),
            in_active_window=in_active,
            can_drain=True,
            recommended_drain_pool=best.pool,
            recommended_drain_model=chosen_model,
            recommended_immediate_model=imm_model,
            reason=best.reason,
            is_anchor_trigger=(best.reason == "morning_5h_anchor"),
            pools=pools,
        )

    # No pool eligible for drain right now -> report primary blocking reason.
    primary = pools[pinned_pool] if pinned_pool else pools["gemini"]
    reasons = f"gemini={pools['gemini'].reason}, claude={pools['claude'].reason}" if not pinned_pool else primary.reason
    return ScheduleDecision(
        now_iso=local_now.isoformat(),
        in_active_window=in_active,
        can_drain=False,
        recommended_drain_pool=primary.pool,
        recommended_drain_model=requested_model if pinned_pool else primary.model,
        recommended_immediate_model=imm_model,
        reason=reasons,
        is_anchor_trigger=False,
        pools=pools,
    )
