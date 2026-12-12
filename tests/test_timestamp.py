import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from jsonschema import FormatChecker

from demo import fixture
from shortlist.common import Blocked
from shortlist.models import validate


class RetrievedAtTests(unittest.TestCase):
    def setUp(self):
        self.job = fixture('job')
        clock = patch('shortlist.models.datetime', wraps=datetime)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.clock.now.return_value = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)

    def check_timestamp(self, timestamp, accepted):
        for formats in (None, []):
            with self.subTest(timestamp=timestamp, formats=formats):
                self.job['retrieved_at'] = timestamp
                with patch('shortlist.models.FormatChecker', return_value=FormatChecker(formats=formats)):
                    if accepted:
                        self.assertIs(validate('job', self.job), self.job)
                        self.assertEqual(self.job['retrieved_at'], timestamp)
                    else:
                        with self.assertRaises(Blocked) as caught:
                            validate('job', self.job)
                        self.assertEqual(caught.exception.reason, 'validation')

    def test_full_timestamps_and_offsets_preserve_input(self):
        for timestamp in (
            '2026-12-12T12:00:00Z',
            '2026-12-12t12:00:00z',
            '2026-12-12T17:30:00+05:30',
            '2026-12-12T06:30:00-05:30',
            '2026-12-12T11:59:59.123456789Z',
            '2024-02-29T23:59:59Z',
        ):
            self.check_timestamp(timestamp, True)

    def test_future_limit_includes_five_minutes(self):
        for timestamp in (
            '2026-12-12T12:00:01Z',
            '2026-12-12T12:04:59.999999Z',
            '2026-12-12T12:05:00Z',
            '2026-12-12T12:05:00.000000000Z',
            '2026-12-12T17:35:00+05:30',
        ):
            self.check_timestamp(timestamp, True)

    def test_future_beyond_limit_rejected_in_any_offset(self):
        for timestamp in (
            '2026-12-12T12:05:00.000001Z',
            '2026-12-12T12:05:00.000000001Z',
            '2026-12-12T17:35:00.000001+05:30',
            '2026-12-12T17:30:00Z',
            '2026-12-12T23:00:00+05:30',
        ):
            self.check_timestamp(timestamp, False)

    def test_incomplete_malformed_and_impossible_values_rejected(self):
        for timestamp in (
            None, 42, True, [], {},
            '2026-12-12', '2026-12-12T12:00:00',
            '2026-12-12T12:00Z', '2026-12-12 12:00:00Z',
            '20261212T120000Z', '2026-12-12T12:00:00+0530',
            '2026-12-12T12:00:00+05', '2026-12-12T12:00:00+05:30:00',
            '2026-12-12T12:00:00.Z', '2026-12-12T12:00:00,1Z',
            '2026-12-12T12:00:00Z\n', '2026-12-12T12:00:00Zextra',
            '2026-02-29T12:00:00Z', '2026-13-01T12:00:00Z',
            '2026-12-12T24:00:00Z', '2026-12-12T12:60:00Z',
            '2026-12-12T12:00:60Z', '2026-12-12T12:00:00+24:00',
            '2026-12-12T12:00:00+05:60', '0000-12-12T12:00:00Z',
        ):
            self.check_timestamp(timestamp, False)

    def test_error_does_not_include_input_values(self):
        secret = 'private-token-value'
        for timestamp in (secret, {'token': secret}, [secret]):
            self.job['retrieved_at'] = timestamp
            with self.assertRaises(Blocked) as caught:
                validate('job', self.job)
            self.assertEqual(caught.exception.reason, 'validation')
            self.assertNotIn(secret, str(caught.exception))


if __name__ == '__main__':
    unittest.main()
