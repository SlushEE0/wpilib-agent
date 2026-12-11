"""Strict, data-only experiment assertions and evidence-bound evaluation.

Assertions are declarative data, never executable expressions.  Evaluation
consumes normalized sample rows (``topic``, ``value``, ``at_s``, ``unit``,
``epoch``, ``initial``, ``evidence``) plus explicit coverage metadata and
returns a per-assertion status with quoted evidence.  Missing coverage, gaps
larger than 100 ms, clock uncertainty beyond the requested discrimination, or
unproven loss make an assertion ``inconclusive`` unless a violation is already
proven by sufficient evidence.
"""
from __future__ import annotations

import math
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# A gap larger than this between consecutive samples of a topic breaks
# continuous-coverage claims (range/dwell/settle/tracking/overshoot).
MAX_GAP_S = 0.1
# Tracking pairs must come from samples no further apart than this and share a
# valid clock epoch.
TRACKING_MAX_SKEW_S = 0.04
# Transition and lifecycle values are equal, except numeric pairs within tolerance.
TRANSITION_MAX_SKEW_S = TRACKING_MAX_SKEW_S
# A topic that never appears inside the assertion window cannot be evaluated.
_MISSING = object()
_UNITLESS = "unitless"

_NUMERIC_TYPES = {"int", "int64", "float", "double"}
_SCALAR_TYPES = _NUMERIC_TYPES | {"boolean", "string"}
_DOTTED = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


Window = Annotated[list[float], Field(min_length=2, max_length=2)]


def _window(value: Window) -> Window:
    start, end = value
    if not (math.isfinite(start) and math.isfinite(end)) or end <= start:
        raise ValueError("window_s must be an inclusive interval of positive width")
    return value


def _selector(value: str | None) -> str | None:
    if value is not None and not _DOTTED.match(value):
        raise ValueError("field selectors must be literal dotted JSON field names")
    return value


class Assertion(_Strict):
    """One declarative assertion over normalized sample rows."""

    name: Annotated[str, Field(min_length=1, max_length=80)]
    type: Literal[
        "input_zero_after",
        "range",
        "transition",
        "dwell",
        "tracking",
        "overshoot",
        "settle",
        "drop_free",
        "command_lifecycle",
    ]
    window_s: Window
    unit: str | None = None
    tolerance: float = Field(default=0.0, ge=0.0)
    topic: str | None = Field(default=None, min_length=1, max_length=1024)
    reference_topic: str | None = Field(default=None, min_length=1, max_length=1024)
    field: str | None = None
    reference_field: str | None = None
    port: int | None = Field(default=None, ge=0, le=5)
    min: float | None = None
    max: float | None = None
    from_value: float | str | bool | None = Field(default=None, alias="from")
    to: float | str | bool | None = None
    min_duration_s: float | None = Field(default=None, ge=0.0)
    target: float | None = None
    max_overshoot: float | None = Field(default=None, ge=0.0)
    max_settle_s: float | None = Field(default=None, ge=0.0)
    start_value: float | str | bool | None = None
    end_value: float | str | bool | None = None

    @field_validator("window_s")
    @classmethod
    def _check_window(cls, value: Window) -> Window:
        return _window(value)

    @field_validator("field", "reference_field")
    @classmethod
    def _check_selector(cls, value: str | None) -> str | None:
        return _selector(value)

    @model_validator(mode="after")
    def _check_kind(self) -> "Assertion":
        t = self.type
        if t == "input_zero_after":
            if self.port is None:
                raise ValueError("input_zero_after requires port")
        else:
            if self.topic is None:
                raise ValueError(f"{t} requires topic")
        if t == "tracking" and self.reference_topic is None:
            raise ValueError("tracking requires reference_topic")
        if t == "range" and (self.min is None or self.max is None):
            raise ValueError("range requires min and max")
        if t in {"range", "dwell"} and self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must not exceed max")
        if t == "transition" and (self.from_value is None or self.to is None):
            raise ValueError("transition requires from and to")
        if t == "dwell" and self.min_duration_s is None:
            raise ValueError("dwell requires min_duration_s")
        if t == "overshoot" and (self.target is None or self.max_overshoot is None):
            raise ValueError("overshoot requires target and max_overshoot")
        if t == "settle" and (self.target is None or self.max_settle_s is None or self.min_duration_s is None):
            raise ValueError("settle requires target, max_settle_s and min_duration_s")
        if t == "command_lifecycle" and (self.start_value is None or self.end_value is None):
            raise ValueError("command_lifecycle requires start_value and end_value")
        return self


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and not isinstance(value, bool) and math.isfinite(value)


def _select(value: Any, selector: str | None) -> Any:
    """Resolve a literal dotted field selector on a decoded sample value."""
    if selector is None:
        return value
    current = value
    for part in selector.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return _MISSING
    return current


def _neutral_axis(value: Any) -> bool:
    return _is_number(value) and abs(value) <= 0.0


def _neutral_button(value: Any) -> bool:
    return value is False


def _neutral_pov(value: Any) -> bool:
    return value == -1


def _row_topic(row: dict) -> str:
    return row.get("topic", "")


def _hid_topic(port: int) -> str:
    return f"/WPILibAgent/HID/{port}"


def _rows_for(rows, topic: str, selector, field_name):
    selected = []
    for row in rows:
        if _row_topic(row) != topic:
            continue
        value = _select(row.get("value"), selector)
        if value is _MISSING:
            continue
        if selector is None:
            selected_unit = row.get("unit", _UNITLESS)
        else:
            selected_unit = _select(row.get("unit"), selector)
            if selected_unit is _MISSING:
                selected_unit = None
        selected.append({**row, "selected": value, "field": field_name,
                         "selected_unit": selected_unit})
    return selected


def _epoch(row: dict):
    return row.get("epoch")


def _at(row: dict) -> float:
    return row["at_s"]


def _value(row: dict):
    return row["selected"]


def _unit_mismatch(assertion, selected):
    """Return conflicting units, or None when comparison units are usable."""
    if assertion.unit is None:
        return None
    units = set()
    for row in selected:
        unit = row.get("selected_unit", _UNITLESS)
        if isinstance(unit, (dict, list, set)):
            return [repr(unit)]
        units.add(unit)
    if len(units) > 1 or any(unit != assertion.unit for unit in units):
        return sorted(str(unit) for unit in units)
    return None


def _same_epoch(left, right):
    return _epoch(left) is not None and _epoch(left) == _epoch(right)


def _same_value(left, right, tolerance):
    if _is_number(left) and _is_number(right):
        return abs(left - right) <= tolerance
    return type(left) is type(right) and left == right


class _Coverage:
    """Per-window coverage: gaps, boundaries and clock adequacy."""

    def __init__(self, window, ak_continuous, clock_uncertainty_s):
        self.start, self.end = window
        self.ak_continuous = ak_continuous
        self.clock_uncertainty_s = clock_uncertainty_s

    def rows_in(self, rows, topic):
        return [r for r in rows if r["topic"] == topic and self.start <= _at(r) <= self.end]

    def gap_free(self, rows, topic):
        if self.ak_continuous:
            return True, []
        times = [_at(r) for r in self.rows_in(rows, topic)]
        gaps = [b - a for a, b in zip(times, times[1:]) if b - a > MAX_GAP_S]
        return (not gaps), gaps

    def boundary_covered(self, rows, topic):
        if self.ak_continuous:
            return True
        selected = self.rows_in(rows, topic)
        if not selected:
            return False
        first, last = selected[0], selected[-1]
        return _at(first) <= self.start + MAX_GAP_S and _at(last) >= self.end - MAX_GAP_S

    def timing_ok(self, requested_discrimination_s):
        if requested_discrimination_s is None:
            return True, None
        if self.clock_uncertainty_s is None:
            return False, "no valid timing mapping"
        if self.clock_uncertainty_s > requested_discrimination_s:
            return False, "clock uncertainty exceeds requested discrimination"
        return True, None


def _inconclusive(assertion: Assertion, reason: str, **evidence) -> dict:
    return {"name": assertion.name, "type": assertion.type, "status": "inconclusive",
            "reason": reason, "evidence": evidence}


def _pass(assertion: Assertion, **evidence) -> dict:
    return {"name": assertion.name, "type": assertion.type, "status": "passed", "evidence": evidence}


def _fail(assertion: Assertion, reason: str, **evidence) -> dict:
    return {"name": assertion.name, "type": assertion.type, "status": "failed",
            "reason": reason, "evidence": evidence}


def _require_coverage(assertion, coverage, rows, topic, requested):
    if not coverage.boundary_covered(rows, topic):
        return _inconclusive(assertion, "insufficient boundary coverage", topic=topic)
    gap_free, gaps = coverage.gap_free(rows, topic)
    if not gap_free:
        return _inconclusive(assertion, "sample gap exceeds 100ms", topic=topic, gaps=gaps)
    timing_ok, reason = coverage.timing_ok(requested)
    if not timing_ok:
        return _inconclusive(assertion, reason, clock_uncertainty_s=coverage.clock_uncertainty_s)
    return None


def _eval_input_zero_after(assertion, rows, coverage, requested):
    port = assertion.port
    topic = _hid_topic(port)
    local = _rows_for(rows, topic, None, "hid")
    window_rows = [r for r in local if assertion.window_s[0] <= _at(r) <= assertion.window_s[1]]
    violations = []
    for row in window_rows:
        value = row.get("value")
        if not isinstance(value, dict):
            violations.append({"at_s": _at(row), "reason": "malformed HID sample",
                               "evidence": row.get("evidence")})
            continue
        axes = value.get("axes", [])
        buttons = value.get("buttons", [])
        povs = value.get("povs", [])
        bad_axes = [i for i, v in enumerate(axes) if not _neutral_axis(v)]
        bad_buttons = [i for i, v in enumerate(buttons) if not _neutral_button(v)]
        bad_povs = [i for i, v in enumerate(povs) if not _neutral_pov(v)]
        if bad_axes or bad_buttons or bad_povs:
            violations.append({"at_s": _at(row), "axes": bad_axes, "buttons": bad_buttons,
                               "povs": bad_povs, "evidence": row.get("evidence")})
    if violations:
        return _fail(assertion, "non-neutral HID observed", violations=violations)
    blocked = _require_coverage(assertion, coverage, window_rows, topic, requested)
    if blocked:
        return blocked
    if not window_rows:
        return _inconclusive(assertion, "no HID samples in window", topic=topic)
    return _pass(assertion, topic=topic, sample_count=len(window_rows))


def _numeric_window(rows, topic, selector, coverage, assertion, requested):
    selected = _rows_for(rows, topic, selector, assertion.type)
    mismatched = _unit_mismatch(assertion, selected)
    if mismatched is not None:
        return None, _inconclusive(assertion, "unit mismatch", topic=topic,
                                   expected_unit=assertion.unit, observed_units=mismatched)
    window_rows = [r for r in selected if assertion.window_s[0] <= _at(r) <= assertion.window_s[1]
                   and _is_number(_value(r))]
    blocked = _require_coverage(assertion, coverage, window_rows, topic, requested)
    if blocked:
        return None, blocked
    return window_rows, None


def _proven_range(violation_rows, assertion):
    violations = [{"at_s": _at(row), "value": _value(row), "evidence": row.get("evidence")}
                  for row in violation_rows]
    return _fail(assertion, "value outside [min,max] beyond tolerance", violations=violations)


def _eval_range(assertion, rows, coverage, requested):
    selected = _rows_for(rows, assertion.topic, assertion.field, assertion.type)
    window_rows = [r for r in selected if assertion.window_s[0] <= _at(r) <= assertion.window_s[1]
                   and _is_number(_value(r))]
    mismatched = _unit_mismatch(assertion, selected)
    if mismatched is not None:
        return _inconclusive(assertion, "unit mismatch", topic=assertion.topic,
                             expected_unit=assertion.unit, observed_units=mismatched)
    lo, hi, tol = assertion.min, assertion.max, assertion.tolerance
    violations = [r for r in window_rows if _value(r) < lo - tol or _value(r) > hi + tol]
    if violations:
        return _proven_range(violations, assertion)
    blocked = _require_coverage(assertion, coverage, window_rows, assertion.topic, requested)
    if blocked:
        return blocked
    if not window_rows:
        return _inconclusive(assertion, "no numeric samples in window", topic=assertion.topic)
    return _pass(assertion, topic=assertion.topic, sample_count=len(window_rows),
                 min=lo, max=hi, tolerance=tol)


def _scalar_window(rows, topic, selector, coverage, assertion, requested):
    selected = _rows_for(rows, topic, selector, assertion.type)
    mismatched = _unit_mismatch(assertion, selected)
    if mismatched is not None:
        return None, _inconclusive(assertion, "unit mismatch", topic=topic,
                                   expected_unit=assertion.unit, observed_units=mismatched)
    window_rows = [r for r in selected if assertion.window_s[0] <= _at(r) <= assertion.window_s[1]
                   and (_is_number(_value(r)) or type(_value(r)) in (str, bool))]
    blocked = _require_coverage(assertion, coverage, window_rows, topic, requested)
    if blocked:
        return None, blocked
    return window_rows, None


def _transition_pair(window_rows, start, end, tolerance):
    """Find an ordered equal-value pair without crossing an epoch change."""
    for index, first in enumerate(window_rows):
        if not _same_value(_value(first), start, tolerance):
            continue
        for reached in window_rows[index + 1:]:
            if not _same_epoch(first, reached):
                break
            if _at(reached) - _at(first) > TRANSITION_MAX_SKEW_S:
                break
            if _same_value(_value(reached), end, tolerance):
                return first, reached
    return None


def _eval_transition(assertion, rows, coverage, requested):
    window_rows, blocked = _scalar_window(rows, assertion.topic, assertion.field, coverage, assertion, requested)
    if blocked:
        return blocked
    if not window_rows:
        return _inconclusive(assertion, "no scalar samples in window", topic=assertion.topic)
    start_v, end_v, tol = assertion.from_value, assertion.to, assertion.tolerance
    pair = _transition_pair(window_rows, start_v, end_v, tol)
    if pair is None:
        return _inconclusive(assertion, "ordered transition not observed within 40ms and one epoch",
                             topic=assertion.topic, from_value=start_v, to=end_v)
    first, reached = pair
    return _pass(assertion, topic=assertion.topic, from_at_s=_at(first), to_at_s=_at(reached),
                 from_value=start_v, to=end_v, tolerance=tol)


def _eval_dwell(assertion, rows, coverage, requested):
    window_rows, blocked = _numeric_window(rows, assertion.topic, assertion.field, coverage, assertion, requested)
    if blocked:
        return blocked
    if not window_rows:
        return _inconclusive(assertion, "no numeric samples in window", topic=assertion.topic)
    lo, hi, tol = assertion.min, assertion.max, assertion.tolerance
    need = assertion.min_duration_s

    def in_band(row):
        v = _value(row)
        return lo - tol <= v <= hi + tol

    # Find the longest continuous in-band segment (allowing for coverage gaps
    # already rejected above, so samples are dense).
    best_start = best_end = None
    seg_start = None
    prev = None
    for row in window_rows:
        if in_band(row):
            if seg_start is None:
                seg_start = row
            prev = row
        else:
            if seg_start is not None and prev is not None:
                if best_start is None or _at(prev) - _at(seg_start) > _at(best_end) - _at(best_start):
                    best_start, best_end = seg_start, prev
            seg_start = None
            prev = None
    if seg_start is not None and prev is not None:
        if best_start is None or _at(prev) - _at(seg_start) > _at(best_end) - _at(best_start):
            best_start, best_end = seg_start, prev
    if best_start is None:
        return _fail(assertion, "no in-band segment observed", topic=assertion.topic, min=lo, max=hi)
    duration = _at(best_end) - _at(best_start)
    if duration + 1e-9 < need:
        return _fail(assertion, "in-band dwell shorter than min_duration_s",
                     topic=assertion.topic, observed_duration_s=duration, min_duration_s=need)
    return _pass(assertion, topic=assertion.topic, dwell_s=duration, min_duration_s=need)


def _eval_tracking(assertion, rows, coverage, requested):
    if assertion.reference_topic is None:
        return _inconclusive(assertion, "tracking requires reference_topic")
    left = [r for r in _rows_for(rows, assertion.topic, assertion.field, assertion.type)
            if assertion.window_s[0] <= _at(r) <= assertion.window_s[1] and _is_number(_value(r))]
    right = [r for r in _rows_for(rows, assertion.reference_topic, assertion.reference_field, "reference")
             if assertion.window_s[0] <= _at(r) <= assertion.window_s[1] and _is_number(_value(r))]
    blocked = _require_coverage(assertion, coverage, left, assertion.topic, requested)
    if blocked:
        return blocked
    blocked = _require_coverage(assertion, coverage, right, assertion.reference_topic, requested)
    if blocked:
        return blocked
    if not left or not right:
        return _inconclusive(assertion, "missing topic samples in window",
                             topic=assertion.topic, reference_topic=assertion.reference_topic)
    # and the same epoch.
    tol = assertion.tolerance
    violations = []
    pairs = 0
    used_right = 0
    right_times = [_at(r) for r in right]
    import bisect
    for lrow in left:
        lt = _at(lrow)
        idx = bisect.bisect_right(right_times, lt) - 1
        if idx < 0:
            continue
        rrow = right[idx]
        skew = lt - _at(rrow)
        if skew > TRACKING_MAX_SKEW_S:
            continue
        if _epoch(lrow) != _epoch(rrow):
            continue
        lv, rv = _value(lrow), _value(rrow)
        if not (_is_number(lv) and _is_number(rv)):
            continue
        pairs += 1
        used_right += 1
        if abs(lv - rv) > tol:
            violations.append({"at_s": lt, "value": lv, "reference": rv,
                               "absolute_error": abs(lv - rv), "evidence": lrow.get("evidence"),
                               "reference_evidence": rrow.get("evidence")})
    if pairs == 0:
        return _inconclusive(assertion, "no same-epoch skewed pairs within 40ms",
                             topic=assertion.topic, reference_topic=assertion.reference_topic)
    if violations:
        return _fail(assertion, "tracking error exceeds tolerance", violations=violations, pairs=pairs)
    return _pass(assertion, topic=assertion.topic, reference_topic=assertion.reference_topic,
                 pairs=pairs, tolerance=tol)


def _eval_overshoot(assertion, rows, coverage, requested):
    selected = _rows_for(rows, assertion.topic, assertion.field, assertion.type)
    mismatched = _unit_mismatch(assertion, selected)
    if mismatched is not None:
        return _inconclusive(assertion, "unit mismatch", topic=assertion.topic,
                             expected_unit=assertion.unit, observed_units=mismatched)
    window_rows = [r for r in selected if assertion.window_s[0] <= _at(r) <= assertion.window_s[1]
                   and _is_number(_value(r))]
    target, margin, tol = assertion.target, assertion.max_overshoot, assertion.tolerance
    limit = target + margin + tol
    violations = [r for r in window_rows if _value(r) > limit]
    if violations:
        return _fail(assertion, "value exceeds target+max_overshoot+tolerance",
                     violations=[{"at_s": _at(row), "value": _value(row), "limit": limit,
                                  "evidence": row.get("evidence")} for row in violations])
    blocked = _require_coverage(assertion, coverage, window_rows, assertion.topic, requested)
    if blocked:
        return blocked
    if not window_rows:
        return _inconclusive(assertion, "no numeric samples in window", topic=assertion.topic)
    peak = max(_value(r) for r in window_rows)
    return _pass(assertion, topic=assertion.topic, peak=peak, limit=limit)


def _eval_settle(assertion, rows, coverage, requested):
    window_rows, blocked = _numeric_window(rows, assertion.topic, assertion.field, coverage, assertion, requested)
    if blocked:
        return blocked
    if not window_rows:
        return _inconclusive(assertion, "no numeric samples in window", topic=assertion.topic)
    target, tol = assertion.target, assertion.tolerance
    deadline = assertion.max_settle_s
    need = assertion.min_duration_s
    lo, hi = target - tol, target + tol

    def in_band(row):
        return lo <= _value(row) <= hi

    # Find the final continuous in-band segment; its earliest start must be
    # within window_start + deadline.
    segments = []
    seg_start = None
    prev = None
    for row in window_rows:
        if in_band(row):
            if seg_start is None:
                seg_start = row
            prev = row
        else:
            if seg_start is not None and prev is not None:
                segments.append((seg_start, prev))
            seg_start = None
            prev = None
    if seg_start is not None and prev is not None:
        segments.append((seg_start, prev))
    if not segments:
        return _fail(assertion, "never settled in band", topic=assertion.topic, target=target, tolerance=tol)
    final_start, final_end = segments[-1]
    duration = _at(final_end) - _at(final_start)
    if duration + 1e-9 < need:
        return _fail(assertion, "final in-band segment shorter than min_duration_s",
                     topic=assertion.topic, observed_duration_s=duration, min_duration_s=need)
    if _at(final_start) > assertion.window_s[0] + deadline + 1e-9:
        return _fail(assertion, "settling started after window_start + max_settle_s",
                     topic=assertion.topic, settle_start_s=_at(final_start),
                     deadline_s=assertion.window_s[0] + deadline)
    return _pass(assertion, topic=assertion.topic, settle_start_s=_at(final_start),
                 dwell_s=duration, target=target, tolerance=tol)


def _eval_drop_free(assertion, rows, coverage, requested):
    window_rows, blocked = _numeric_window(rows, assertion.topic, assertion.field, coverage, assertion, requested)
    if blocked:
        return blocked
    if not window_rows:
        return _inconclusive(assertion, "no numeric samples in window", topic=assertion.topic)
    # A drop-free assertion fails only on an actually observed non-finite value.
    # Gaps and missing coverage are handled by _require_coverage above.
    violations = [r for r in window_rows if not _is_number(_value(r))]
    if violations:
        return _fail(assertion, "non-finite or invalid value observed",
                     violations=[{"at_s": _at(r), "evidence": r.get("evidence")} for r in violations])
    return _pass(assertion, topic=assertion.topic, sample_count=len(window_rows))


def _eval_command_lifecycle(assertion, rows, coverage, requested):
    window_rows, blocked = _scalar_window(rows, assertion.topic, assertion.field, coverage, assertion, requested)
    if blocked:
        return blocked
    if not window_rows:
        return _inconclusive(assertion, "no scalar samples in window", topic=assertion.topic)
    start_v, end_v, tol = assertion.start_value, assertion.end_value, assertion.tolerance
    pair = _transition_pair(window_rows, start_v, end_v, tol)
    if pair is None:
        return _inconclusive(assertion, "ordered lifecycle not observed within 40ms and one epoch",
                             topic=assertion.topic, start_value=start_v, end_value=end_v)
    first, reached = pair
    active_span = _at(reached) - _at(first)
    if active_span <= 0:
        return _fail(assertion, "command lifecycle has no active span", topic=assertion.topic)
    return _pass(assertion, topic=assertion.topic, start_at_s=_at(first), end_at_s=_at(reached),
                 active_span_s=active_span)


_EVALUATORS = {
    "input_zero_after": _eval_input_zero_after,
    "range": _eval_range,
    "transition": _eval_transition,
    "dwell": _eval_dwell,
    "tracking": _eval_tracking,
    "overshoot": _eval_overshoot,
    "settle": _eval_settle,
    "drop_free": _eval_drop_free,
    "command_lifecycle": _eval_command_lifecycle,
}


def _normalize_rows(samples):
    """Validate and normalize sample rows into a list of dicts."""
    rows = []
    for sample in samples:
        if not isinstance(sample, dict):
            raise ValueError("each sample must be an object")
        topic = sample.get("topic")
        if not isinstance(topic, str) or not topic:
            raise ValueError("sample.topic must be a non-empty string")
        at_s = sample.get("at_s")
        if not _is_number(at_s):
            raise ValueError("sample.at_s must be a finite number")
        value = sample.get("value")
        epoch = sample.get("epoch")
        unit = sample.get("unit")
        initial = bool(sample.get("initial", False))
        evidence = sample.get("evidence")
        rows.append({"topic": topic, "value": value, "at_s": float(at_s), "unit": unit,
                     "epoch": epoch, "initial": initial, "evidence": evidence})
    rows.sort(key=lambda r: r["at_s"])
    return rows


def _requested_discrimination(assertions):
    """Smallest timing discrimination any assertion actually needs."""
    needs = []
    for a in assertions:
        if a.type == "dwell":
            needs.append(a.min_duration_s)
        elif a.type == "settle":
            needs.append(a.max_settle_s)
        elif a.type in {"tracking", "transition", "command_lifecycle"}:
            needs.append(TRACKING_MAX_SKEW_S)
    return min(needs) if needs else None


def evaluate(assertions, samples, *, missing=(), uncertain=(), ak_continuous=False,
             clock_uncertainty_s=None, possible_loss=False, upstream_loss_count=None):
    """Evaluate ``assertions`` against normalized ``samples``.

    Returns ``{"status": overall, "assertions": [...], "missing": [...],
    "uncertain": [...], "ak_continuous": bool, "clock_uncertainty_s": ...,
    "possible_loss": bool, "upstream_loss_count": int|None}``.  Overall status
    is ``failed`` if any assertion is a proven violation, else ``inconclusive``
    if any assertion is inconclusive (or loss is unproven while an assertion
    passed), else ``passed``.
    """
    if isinstance(assertions, dict):
        assertions = [assertions]
    parsed = [a if isinstance(a, Assertion) else Assertion.model_validate(a) for a in assertions]
    rows = _normalize_rows(samples)

    requested = _requested_discrimination(parsed)
    results = []
    for assertion in parsed:
        coverage = _Coverage(assertion.window_s, ak_continuous, clock_uncertainty_s)
        evaluator = _EVALUATORS[assertion.type]
        result = evaluator(assertion, rows, coverage, requested)
        result["evidence"] = {**result.get("evidence", {}), "requested_discrimination_s": requested,
                              "assertion_sha256": __import__("hashlib").sha256(
                                  assertion.model_dump_json(by_alias=True).encode()).hexdigest()}
        results.append(result)

    loss_unproven = bool(possible_loss) and upstream_loss_count is None
    missing, uncertain = set(missing), set(uncertain)
    for assertion, result in zip(parsed, results):
        if result["status"] != "passed":
            continue
        topics = {assertion.topic, assertion.reference_topic} - {None}
        if assertion.type == "input_zero_after":
            topics = {_hid_topic(assertion.port)}
        related_missing = topics & missing
        if related_missing:
            result["status"] = "inconclusive"
            result["reason"] = "required topic missing"
            result["evidence"] = {**result["evidence"], "missing_topics": sorted(related_missing)}
        elif loss_unproven or topics & uncertain:
            result["status"] = "inconclusive"
            result["reason"] = ("possible upstream loss with unknown count" if loss_unproven
                                else "uncertain topic coverage")
            result["evidence"] = {**result["evidence"], "uncertain_topics": sorted(topics & uncertain)}

    statuses = [r["status"] for r in results]
    if "failed" in statuses:
        overall = "failed"
    elif "inconclusive" in statuses:
        overall = "inconclusive"
    else:
        overall = "passed"
    return {"status": overall, "assertions": results, "missing": list(missing),
            "uncertain": list(uncertain), "ak_continuous": bool(ak_continuous),
            "clock_uncertainty_s": clock_uncertainty_s,
            "possible_loss": bool(possible_loss),
            "upstream_loss_count": upstream_loss_count}
__all__ = ["Assertion", "evaluate"]
