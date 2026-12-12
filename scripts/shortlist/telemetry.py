"""Private, best-effort local telemetry; SQLite transactions serialize writers.

Only allowlisted values are stored in telemetry/telemetry.sqlite. Reporting never
returns raw rows or error messages. A missing store is an empty report; invalid
rows and unreadable stores increment diagnostics. No network or external service
is used. Run completeness means at least one start and no end for that UUID.
"""

from contextlib import closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
from time import perf_counter
from uuid import UUID, uuid4


STAGES = frozenset(("intake", "discovery", "questions", "tailoring", "render",
                    "content_gate", "pdf_gate", "approval", "submission", "workflow"))
OUTCOMES = frozenset(("start", "pass", "fail", "blocked", "skip", "end"))
REASONS = frozenset(("validation", "unsupported", "stale", "missing_evidence",
                     "duplicate", "needs_human", "timeout", "io_error", "unknown",
                     "success"))
COUNTS = frozenset(("jobs", "claims", "questions", "resolved", "checks",
                    "failed_checks", "retries"))
CHECK_IDS = frozenset((
    "duplicate_claim", "unknown_claim", "required_claim_missing",
    "incomplete_requirement_map", "unknown_mapping_claim", "coverage_without_evidence",
    "priority_gap", "new_number", "metric_context_lost", "delivery_status_lost",
    "ownership_inflation", "two_line_reason_missing", "unknown_summary_claim",
    "summary_new_number", "unsupported_skill", "unsupported_answer",
    "answer_scope_mismatch", "answer_new_number", "jd_not_parsed", "missing_form",
    "page_count", "bad_unicode", "text_or_reading_order", "page_size", "font_unicode",
    "font_family", "font_not_embedded", "links", "overflow", "typography", "overlap",
    "line_plan",
))
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def _valid(event):
    required = {"stage", "outcome", "run_id"}
    if type(event) is not dict or not required <= event.keys():
        return False
    if event.keys() - required - {"reason", "duration_ms", "counts", "timestamp_utc", "check_id"}:
        return False
    for key, values in (("stage", STAGES), ("outcome", OUTCOMES),
                        ("reason", REASONS), ("check_id", CHECK_IDS)):
        if key in event and (type(event[key]) is not str or event[key] not in values):
            return False
    run_id = event["run_id"]
    if type(run_id) is not str or len(run_id) != 36:
        return False
    try:
        if str(UUID(run_id)) != run_id:
            return False
    except ValueError:
        return False
    if "timestamp_utc" in event:
        timestamp = event["timestamp_utc"]
        if type(timestamp) is not str or len(timestamp) != 27:
            return False
        try:
            if datetime.strptime(timestamp, _TIME_FORMAT).strftime(_TIME_FORMAT) != timestamp:
                return False
        except ValueError:
            return False
    if "duration_ms" in event:
        value = event["duration_ms"]
        if type(value) not in (int, float) or value < 0 or not math.isfinite(value):
            return False
    if "counts" in event:
        counts = event["counts"]
        if type(counts) is not dict or counts.keys() - COUNTS:
            return False
        if any(type(value) is not int or value < 0 for value in counts.values()):
            return False
    return True


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _duration_summary():
    return {"count": 0, "total_ms": 0.0, "mean_ms": None,
            "min_ms": None, "max_ms": None}


def _add_duration(summary, value):
    summary["count"] += 1
    for field, operation in (("min_ms", min), ("max_ms", max)):
        previous = summary[field]
        summary[field] = value if previous is None else operation(previous, value)
    if summary["total_ms"] is not None:
        total = summary["total_ms"] + value
        if math.isfinite(total):
            summary["total_ms"] = total
            summary["mean_ms"] = total / summary["count"]
        else:
            summary["total_ms"] = summary["mean_ms"] = None
            return True
    return False


class _Operation:
    """Best-effort operation tracking; helper failures never replace task errors."""

    def __init__(self, telemetry, stage):
        self.telemetry, self.stage = telemetry, stage
        self.run_id, self.started = None, None
        self.counts = {}
        self.outcome, self.reason = "pass", None

    def _emit(self, outcome, **fields):
        before = self.telemetry.failure_count
        try:
            success = self.telemetry.event(self.stage, outcome, run_id=self.run_id, **fields)
            if not success and self.telemetry.enabled is True and self.telemetry.failure_count == before:
                self.telemetry._failed()
            return success is True
        except Exception:
            return self.telemetry._failed()

    def __enter__(self):
        try:
            self.run_id = str(uuid4())
            self.started = perf_counter()
        except Exception:
            self.telemetry._failed()
        self._emit("start")
        return self

    def count(self, key, value):
        """Accumulate an allowlisted counter; invalid values return False."""
        if type(key) is not str or key not in COUNTS or type(value) is not int or value < 0:
            return self.telemetry._failed()
        self.counts[key] = self.counts.get(key, 0) + value
        return True

    def result(self, outcome, reason=None):
        """Set the terminal outcome explicitly, including skipped or failed work."""
        if type(outcome) is not str or outcome not in OUTCOMES:
            return self.telemetry._failed()
        if reason is not None and (type(reason) is not str or reason not in REASONS):
            return self.telemetry._failed()
        self.outcome, self.reason = outcome, reason
        return True

    def check(self, check_id, passed: bool):
        """Emit a check code and pass/fail only, without text or freeform IDs."""
        if type(check_id) is not str or check_id not in CHECK_IDS or type(passed) is not bool:
            return self.telemetry._failed()
        return self._emit("pass" if passed else "fail", check_id=check_id)

    def __exit__(self, error_type, error, traceback):
        if error_type is not None:
            self.outcome, self.reason = "blocked", "unknown"
            try:
                reason = getattr(error, "reason", None)
                if type(reason) is str and reason in REASONS:
                    self.reason = reason
            except Exception:
                pass
        duration = None
        try:
            if self.started is not None:
                duration = max(0.0, (perf_counter() - self.started) * 1000)
        except Exception:
            self.telemetry._failed()
        self._emit(self.outcome, reason=self.reason, counts=self.counts)
        self._emit("end", duration_ms=duration)
        return False


class Telemetry:
    def __init__(self, workspace: Path, enabled: bool = True):
        self.workspace = workspace
        self.enabled = enabled
        self._failure_count = 0

    @property
    def failure_count(self):
        """Failed writes, invalid tracker values and report storage failures.

        Disabled writes are intentional and do not increment this counter.
        """
        return self._failure_count

    def _failed(self):
        self._failure_count += 1
        return False

    def operation(self, stage):
        """Track start/result/end using one UUID; duration is measured on end."""
        return _Operation(self, stage)

    @property
    def _path(self):
        return Path(self.workspace) / "telemetry" / "telemetry.sqlite"

    def event(self, stage, outcome, *, run_id, reason=None, duration_ms=None,
              counts=None, check_id=None) -> bool:
        """Return False on disabled, invalid, or unavailable storage; never raise."""
        if self.enabled is not True:
            return False
        try:
            event = {"stage": stage, "outcome": outcome, "run_id": run_id,
                     "timestamp_utc": datetime.now(timezone.utc).strftime(_TIME_FORMAT)}
            for key, value in (("reason", reason), ("duration_ms", duration_ms),
                               ("counts", counts), ("check_id", check_id)):
                if value is not None:
                    event[key] = value
            if not _valid(event):
                return self._failed()
            payload = json.dumps(event, allow_nan=False, separators=(",", ":"))
            path = self._path
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with closing(sqlite3.connect(path, timeout=5)) as connection:
                with connection:
                    connection.execute("CREATE TABLE IF NOT EXISTS events "
                                       "(id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
                    connection.execute("INSERT INTO events(payload) VALUES (?)", (payload,))
            return True
        except Exception:
            return self._failed()

    def report(self) -> dict:
        """Aggregate validated rows only; durations include measured events only.

        An overflowing duration total/mean is null with a diagnostic, while
        individual finite timings, counts, minima and maxima remain available.
        """
        result = {"event_count": 0, "stages": {}, "outcomes": {}, "reasons": {},
                  "counts": {}, "durations": _duration_summary(),
                  "stage_outcomes": {}, "stage_durations": {}, "daily": {},
                  "check_outcomes": {},
                  "incomplete_runs": [], "diagnostics": {"invalid_entries": 0,
                  "store_errors": 0, "duration_overflow": 0}}
        started, ended = set(), set()
        durations = result["durations"]
        try:
            path = self._path
            if not path.exists():
                return result
            uri = path.absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
                for (payload,) in connection.execute("SELECT payload FROM events ORDER BY id"):
                    try:
                        event = json.loads(payload, object_pairs_hook=_unique_object)
                        if not _valid(event):
                            raise ValueError("invalid event")
                    except Exception:
                        result["diagnostics"]["invalid_entries"] += 1
                        continue
                    result["event_count"] += 1
                    stage, outcome = event["stage"], event["outcome"]
                    stage_outcomes = result["stage_outcomes"].setdefault(stage, {})
                    stage_outcomes[outcome] = stage_outcomes.get(outcome, 0) + 1
                    if "check_id" in event:
                        checks = result["check_outcomes"].setdefault(event["check_id"], {})
                        checks[outcome] = checks.get(outcome, 0) + 1
                    if "timestamp_utc" in event:
                        day = event["timestamp_utc"][:10]
                        daily = result["daily"].setdefault(day, {}).setdefault(stage, {})
                        daily[outcome] = daily.get(outcome, 0) + 1
                    for field, group in (("stage", "stages"), ("outcome", "outcomes"),
                                         ("reason", "reasons")):
                        if field in event:
                            key = event[field]
                            result[group][key] = result[group].get(key, 0) + 1
                    for key, value in event.get("counts", {}).items():
                        result["counts"][key] = result["counts"].get(key, 0) + value
                    if event["outcome"] == "start":
                        started.add(event["run_id"])
                    elif event["outcome"] == "end":
                        ended.add(event["run_id"])
                    if "duration_ms" in event:
                        value = event["duration_ms"]
                        if _add_duration(durations, value):
                            result["diagnostics"]["duration_overflow"] += 1
                        stage_summary = result["stage_durations"].setdefault(stage, _duration_summary())
                        _add_duration(stage_summary, value)
        except Exception:
            result["diagnostics"]["store_errors"] += 1
            self._failed()
        result["incomplete_runs"] = sorted(started - ended)
        return result
