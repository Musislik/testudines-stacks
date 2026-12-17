"""Server-side validation of user-editable settings and job submission fields.

Before this module existed, `/api/settings` stored any string it was given. A typo
such as "22-08" in a time window silently disabled drain scheduling (the window
parser returns False for unparsable input), and a non-numeric percentage could
break quota math in agy-quota. Validation here mirrors the limits of the HTML form.
"""

from __future__ import annotations

import math
import re

VALID_PROVIDERS = frozenset({"agy", "gemini-api", "claude-api"})
VALID_SCHEDULE_MODES = frozenset({"immediate", "drain"})
VALID_IDLE_ACTIONS = frozenset({"review", "sandbox", "none"})

_WINDOW_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
_CLOCK_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")

# field -> (type, minimum, maximum); limits match the HTML settings form.
NUMERIC_SETTING_LIMITS: dict[str, tuple[type, float, float]] = {
    "agy_daytime_5h_reserve_pct": (int, 0, 95),
    "agy_pre_reset_5h_minutes": (int, 0, 290),
    "agy_pre_reset_5h_floor_pct": (int, 0, 95),
    "agy_weekly_daily_reserve_pct": (float, 0, 30),
    "agy_weekly_extra_buffer_days": (float, 0, 5),
    "agy_weekly_burn_per_5h_pct": (float, 2, 100),
    "agy_pre_reset_weekly_minutes": (int, 0, 1440),
}


def validate_time_window(value: str, field: str = "window") -> str:
    """Return the normalized HH:MM-HH:MM window or raise ValueError."""
    m = _WINDOW_RE.match(value or "")
    if not m:
        raise ValueError(f"{field} must have the form HH:MM-HH:MM, got {value!r}")
    h1, m1, h2, m2 = (int(g) for g in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        raise ValueError(f"{field} contains an out-of-range time: {value!r}")
    return f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}"


def validate_clock(value: str, field: str = "time", allow_empty: bool = False) -> str:
    """Return the normalized HH:MM clock value (or empty when allowed)."""
    if not (value or "").strip():
        if allow_empty:
            return ""
        raise ValueError(f"{field} must not be empty")
    m = _CLOCK_RE.match(value)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError(f"{field} must have the form HH:MM, got {value!r}")
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


def validate_numeric_setting(field: str, raw: object) -> str:
    """Validate a numeric setting against NUMERIC_SETTING_LIMITS; return its string form."""
    kind, low, high = NUMERIC_SETTING_LIMITS[field]
    text = str(raw).strip()
    try:
        number = int(text) if kind is int else float(text)
    except ValueError:
        label = "an integer" if kind is int else "a number"
        raise ValueError(f"{field} must be {label}, got {raw!r}") from None
    if isinstance(number, float) and not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number, got {raw!r}")
    if number < low or number > high:
        raise ValueError(f"{field} must be between {low:g} and {high:g}, got {text}")
    return text


def validate_choice(field: str, value: str, allowed: frozenset[str]) -> str:
    """Validate that value (case-insensitively) is one of allowed; return normalized form."""
    norm = (value or "").strip().lower()
    if norm not in allowed:
        raise ValueError(f"{field} must be one of {sorted(allowed)}, got {value!r}")
    return norm
