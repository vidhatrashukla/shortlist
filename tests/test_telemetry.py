import json
from contextlib import closing
from datetime import datetime, timezone
import multiprocessing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from shortlist.telemetry import CHECK_IDS, Telemetry


def _write_events(arguments):
    workspace, run_id = arguments
    telemetry = Telemetry(Path(workspace))
    return sum(telemetry.event("workflow", "pass", run_id=run_id) for _ in range(20))


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.workspace = Path(self.directory.name)
        self.telemetry = Telemetry(self.workspace)
        self.run_id = str(uuid4())

    def test_aggregates_and_incomplete_runs(self):
        complete = str(uuid4())
        self.assertTrue(self.telemetry.event("workflow", "start", run_id=complete))
        self.assertTrue(self.telemetry.event("workflow", "end", run_id=complete))
        self.assertTrue(self.telemetry.event("render", "start", run_id=self.run_id))
        self.assertTrue(self.telemetry.event("render", "pass", run_id=self.run_id,
                                           reason="success", duration_ms=10,
                                           counts={"jobs": 1, "checks": 2}))
        self.assertTrue(self.telemetry.event("pdf_gate", "fail", run_id=self.run_id,
                                           reason="validation", duration_ms=20.5,
                                           counts={"checks": 3, "failed_checks": 1}))
        report = self.telemetry.report()
        self.assertEqual(report["event_count"], 5)
        self.assertEqual(report["stages"], {"workflow": 2, "render": 2, "pdf_gate": 1})
        self.assertEqual(report["outcomes"], {"start": 2, "end": 1, "pass": 1, "fail": 1})
        self.assertEqual(report["reasons"], {"success": 1, "validation": 1})
        self.assertEqual(report["counts"], {"jobs": 1, "checks": 5, "failed_checks": 1})
        self.assertEqual(report["durations"], {"count": 2, "total_ms": 30.5,
                         "mean_ms": 15.25, "min_ms": 10, "max_ms": 20.5})
        self.assertEqual(report["incomplete_runs"], [self.run_id])
        self.assertEqual(report["stage_outcomes"]["render"], {"start": 1, "pass": 1})
        self.assertEqual(report["stage_durations"]["render"]["mean_ms"], 10)
        self.assertEqual(report["stage_durations"]["pdf_gate"]["count"], 1)

    def _stored_events(self):
        with closing(sqlite3.connect(self.workspace / "telemetry" / "telemetry.sqlite")) as connection:
            return [json.loads(row[0]) for row in connection.execute("SELECT payload FROM events ORDER BY id")]

    def test_timestamps_are_internal_utc_and_daily_counts_are_grouped(self):
        before = datetime.now(timezone.utc)
        self.assertTrue(self.telemetry.event("render", "pass", run_id=self.run_id))
        after = datetime.now(timezone.utc)
        event = self._stored_events()[0]
        timestamp = datetime.strptime(event["timestamp_utc"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        self.assertLessEqual(before, timestamp)
        self.assertLessEqual(timestamp, after)
        store = self.workspace / "telemetry" / "telemetry.sqlite"
        with closing(sqlite3.connect(store)) as connection, connection:
            rows = [{**event, "timestamp_utc": "2025-01-01T23:59:59.000000Z"},
                    {**event, "timestamp_utc": "2025-01-02T00:00:00.000000Z"},
                    {**event, "timestamp_utc": "2025-01-02T00:00:01.000000Z", "outcome": "fail"},
                    {"stage": "intake", "outcome": "pass", "run_id": self.run_id}]
            connection.executemany("INSERT INTO events(payload) VALUES (?)", ((json.dumps(row),) for row in rows))
        report = self.telemetry.report()
        self.assertEqual(report["daily"]["2025-01-01"], {"render": {"pass": 1}})
        self.assertEqual(report["daily"]["2025-01-02"], {"render": {"pass": 1, "fail": 1}})
        self.assertEqual(report["event_count"], 5)
        self.assertEqual(report["stage_outcomes"]["intake"], {"pass": 1})
        self.assertEqual(sum(sum(sum(outcomes.values()) for outcomes in stages.values())
                             for stages in report["daily"].values()), 4)

    def test_operation_tracks_one_uuid_counts_and_measured_duration(self):
        with patch("shortlist.telemetry.perf_counter", side_effect=[10, 10.125]):
            with self.telemetry.operation("questions") as tracker:
                self.assertTrue(tracker.count("questions", 2))
                self.assertTrue(tracker.count("questions", 1))
                self.assertTrue(tracker.count("resolved", 1))
        events = self._stored_events()
        self.assertEqual([event["outcome"] for event in events], ["start", "pass", "end"])
        self.assertEqual(len({event["run_id"] for event in events}), 1)
        self.assertEqual(events[1]["counts"], {"questions": 3, "resolved": 1})
        self.assertEqual(events[2]["duration_ms"], 125)
        report = self.telemetry.report()
        self.assertEqual(report["durations"]["count"], 1)
        self.assertEqual(report["stage_durations"]["questions"]["total_ms"], 125)
        self.assertEqual(report["incomplete_runs"], [])
        self.assertEqual(self.telemetry.failure_count, 0)

    def test_operation_explicit_skip_and_fail_results(self):
        for outcome, reason in (("skip", "duplicate"), ("fail", "validation")):
            with self.telemetry.operation("content_gate") as tracker:
                self.assertTrue(tracker.result(outcome, reason))
        report = self.telemetry.report()
        self.assertEqual(report["stage_outcomes"]["content_gate"],
                         {"start": 2, "skip": 1, "end": 2, "fail": 1})
        self.assertEqual(report["reasons"], {"duplicate": 1, "validation": 1})

    def test_operation_preserves_errors_and_sanitizes_exception_reasons(self):
        class BrokenReason(Exception):
            @property
            def reason(self):
                raise RuntimeError("sensitive exception details")

        errors = [RuntimeError("sensitive exception details") for _ in range(2)]
        errors[0].reason = "missing_evidence"
        errors[1].reason = "sensitive exception details"
        errors.append(BrokenReason("sensitive exception details"))
        for error in errors:
            with self.assertRaises(type(error)) as caught:
                with self.telemetry.operation("approval"):
                    raise error
            self.assertIs(caught.exception, error)
        report = self.telemetry.report()
        self.assertEqual(report["stage_outcomes"]["approval"], {"start": 3, "blocked": 3, "end": 3})
        self.assertEqual(report["reasons"], {"missing_evidence": 1, "unknown": 2})
        self.assertNotIn("sensitive", json.dumps(self._stored_events()))
        self.assertEqual(report["incomplete_runs"], [])

    def test_operation_failures_do_not_affect_task_and_are_counted(self):
        with patch("shortlist.telemetry.sqlite3.connect", side_effect=OSError("private details")):
            with self.telemetry.operation("intake"):
                task_result = 42
        self.assertEqual(task_result, 42)
        self.assertEqual(self.telemetry.failure_count, 3)
        original = ValueError("task error")
        with patch.object(self.telemetry, "event", side_effect=RuntimeError("telemetry error")):
            with self.assertRaises(ValueError) as caught:
                with self.telemetry.operation("intake"):
                    raise original
        self.assertIs(caught.exception, original)
        self.assertEqual(self.telemetry.failure_count, 6)

    def test_operation_invalid_tracker_values_are_rejected(self):
        with self.telemetry.operation("intake") as tracker:
            self.assertFalse(tracker.count("secret", "private details"))
            self.assertFalse(tracker.count("jobs", True))
            self.assertFalse(tracker.count("jobs", -1))
            self.assertFalse(tracker.result("private details"))
            self.assertFalse(tracker.result("pass", "private details"))
        self.assertEqual(self.telemetry.failure_count, 5)
        self.assertNotIn("private details", json.dumps(self._stored_events()))
        self.assertEqual(self.telemetry.report()["outcomes"]["pass"], 1)

    def test_check_events_are_allowlisted_and_aggregated_by_code(self):
        with self.telemetry.operation("content_gate") as tracker:
            self.assertTrue(tracker.check("duplicate_claim", True))
            self.assertTrue(tracker.check("duplicate_claim", False))
            self.assertTrue(tracker.check("duplicate_claim", True))
            tracker.result("fail", "validation")
        self.assertTrue(self.telemetry.event("pdf_gate", "fail", run_id=self.run_id,
                                           check_id="page_count"))
        report = self.telemetry.report()
        self.assertEqual(report["check_outcomes"], {
            "duplicate_claim": {"pass": 2, "fail": 1}, "page_count": {"fail": 1}})
        operation_events = self._stored_events()[:-1]
        self.assertEqual(len({event["run_id"] for event in operation_events}), 1)
        checks = [event for event in operation_events if "check_id" in event]
        self.assertEqual([event["outcome"] for event in checks], ["pass", "fail", "pass"])
        self.assertEqual({event["check_id"] for event in checks}, {"duplicate_claim"})
        self.assertTrue(all(set(event) == {"stage", "outcome", "run_id", "timestamp_utc", "check_id"}
                            for event in checks))

    def test_check_ids_and_results_reject_sensitive_or_nonboolean_values(self):
        secret = "claim-id-123 private claim text /private/resume.pdf"
        for check_id in (secret, "page_count\n" + secret, "", [], {}, 1, True):
            with self.subTest(check_id=check_id):
                self.assertFalse(self.telemetry.event("content_gate", "pass", run_id=self.run_id,
                                                      check_id=check_id))
        self.assertFalse((self.workspace / "telemetry").exists())
        with self.telemetry.operation("content_gate") as tracker:
            for check_id in (secret, [], None):
                self.assertFalse(tracker.check(check_id, True))
            for passed in ("true", "false", 0, 1, None, []):
                self.assertFalse(tracker.check("unknown_claim", passed))
        self.assertEqual(self.telemetry.report()["check_outcomes"], {})
        self.assertNotIn(secret, json.dumps(self._stored_events()))

    def test_all_requested_check_codes_are_supported_and_corrupt_codes_are_rejected(self):
        expected = {"duplicate_claim", "unknown_claim", "required_claim_missing",
                    "incomplete_requirement_map", "unknown_mapping_claim", "coverage_without_evidence",
                    "priority_gap", "new_number", "metric_context_lost", "delivery_status_lost",
                    "ownership_inflation", "two_line_reason_missing", "unknown_summary_claim",
                    "summary_new_number", "unsupported_skill", "unsupported_answer", "answer_scope_mismatch",
                    "answer_new_number", "jd_not_parsed", "missing_form", "page_count", "bad_unicode",
                    "text_or_reading_order", "page_size", "font_unicode", "font_family", "font_not_embedded",
                    "links", "overflow", "typography", "overlap", "line_plan"}
        self.assertEqual(CHECK_IDS, expected)
        for check_id in expected:
            self.assertTrue(self.telemetry.event("content_gate", "pass", run_id=self.run_id,
                                                check_id=check_id))
        with closing(sqlite3.connect(self.workspace / "telemetry" / "telemetry.sqlite")) as connection, connection:
            connection.execute("INSERT INTO events(payload) VALUES (?)", (json.dumps({
                "stage": "content_gate", "outcome": "fail", "run_id": self.run_id,
                "check_id": "private claim text"}),))
        report = self.telemetry.report()
        self.assertEqual(report["check_outcomes"], {code: {"pass": 1} for code in expected})
        self.assertEqual(report["diagnostics"]["invalid_entries"], 1)
        self.assertNotIn("private claim text", json.dumps(report))

    def test_sensitive_and_invalid_fields_are_rejected_without_writes(self):
        secret = "secret@example.com /private/job answer=confidential"
        cases = [{"stage": secret}, {"stage": []}, {"outcome": secret},
                 {"outcome": {}}, {"run_id": secret}, {"run_id": uuid4()},
                 {"reason": secret}, {"reason": 42}, {"reason": ""},
                 {"counts": {"answer": secret}}, {"counts": {"jobs": secret}},
                 {"counts": {"jobs": True}}, {"counts": {"jobs": -1}},
                 {"counts": {"jobs": 1.2}}, {"counts": []},
                 {"duration_ms": secret}, {"duration_ms": True},
                 {"duration_ms": -1}, {"duration_ms": float("nan")},
                 {"duration_ms": float("inf")}, {"duration_ms": 10 ** 1000}]
        for update in cases:
            with self.subTest(update=update):
                arguments = {"stage": "intake", "outcome": "pass", "run_id": self.run_id}
                arguments.update(update)
                self.assertFalse(self.telemetry.event(**arguments))
        self.assertFalse((self.workspace / "telemetry").exists())
        self.assertNotIn(secret, json.dumps(self.telemetry.report()))

    def test_disabled_writes_and_missing_report_do_not_create_store(self):
        telemetry = Telemetry(self.workspace, enabled=False)
        self.assertFalse(telemetry.event("workflow", "start", run_id=self.run_id))
        self.assertEqual(telemetry.report()["event_count"], 0)
        self.assertFalse((self.workspace / "telemetry").exists())
        with telemetry.operation("workflow") as tracker:
            tracker.count("jobs", 1)
        self.assertEqual(telemetry.failure_count, 0)
        self.assertFalse((self.workspace / "telemetry").exists())

    def test_malformed_database_and_io_failure(self):
        store = self.workspace / "telemetry" / "telemetry.sqlite"
        store.parent.mkdir()
        store.write_bytes(b"not a sqlite database")
        self.assertFalse(self.telemetry.event("workflow", "start", run_id=self.run_id))
        self.assertEqual(self.telemetry.report()["diagnostics"]["store_errors"], 1)
        blocked_workspace = self.workspace / "file"
        blocked_workspace.write_text("file blocks directory creation")
        self.assertFalse(Telemetry(blocked_workspace).event("workflow", "start", run_id=self.run_id))

    def test_failure_is_best_effort(self):
        with patch("shortlist.telemetry.sqlite3.connect", side_effect=OSError("private details")):
            self.assertFalse(self.telemetry.event("workflow", "start", run_id=self.run_id))

    def test_corrupt_rows_are_diagnostics_without_leaking_content(self):
        self.assertTrue(self.telemetry.event("workflow", "start", run_id=self.run_id))
        store = self.workspace / "telemetry" / "telemetry.sqlite"
        with closing(sqlite3.connect(store)) as connection, connection:
            valid = {"stage": "intake", "outcome": "pass", "run_id": self.run_id}
            rows = ["not json", json.dumps({**valid, "secret": "sensitive"}),
                    json.dumps({**valid, "stage": "sensitive"}),
                    json.dumps({**valid, "duration_ms": float("nan")}),
                    json.dumps({**valid, "timestamp_utc": "private details"}),
                    json.dumps({**valid, "timestamp_utc": "2025-99-99T00:00:00.000000Z"}),
                    '{"stage":"sensitive","stage":"intake","outcome":"pass",'
                    '"run_id":' + json.dumps(self.run_id) + '}']
            connection.executemany("INSERT INTO events(payload) VALUES (?)", ((row,) for row in rows))
        report = self.telemetry.report()
        self.assertEqual(report["event_count"], 1)
        self.assertEqual(report["diagnostics"]["invalid_entries"], len(rows))
        self.assertNotIn("sensitive", json.dumps(report))

    def test_duration_overflow_is_safe(self):
        for _ in range(2):
            self.assertTrue(self.telemetry.event("render", "pass", run_id=self.run_id, duration_ms=1e308))
        report = self.telemetry.report()
        self.assertIsNone(report["durations"]["total_ms"])
        self.assertIsNone(report["durations"]["mean_ms"])
        self.assertEqual(report["durations"]["count"], 2)
        self.assertEqual(report["diagnostics"]["duration_overflow"], 1)
        json.dumps(report, allow_nan=False)

    def test_concurrent_process_writes(self):
        arguments = [(str(self.workspace), str(uuid4())) for _ in range(4)]
        with multiprocessing.get_context("spawn").Pool(4) as pool:
            self.assertEqual(pool.map(_write_events, arguments), [20] * 4)
        report = self.telemetry.report()
        self.assertEqual(report["event_count"], 80)
        self.assertEqual(report["outcomes"], {"pass": 80})
        self.assertEqual(report["diagnostics"]["store_errors"], 0)


if __name__ == "__main__":
    unittest.main()
