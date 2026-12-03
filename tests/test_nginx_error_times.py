# Run from the repo root: python -m unittest discover -s tests -t .
from __future__ import annotations

import os
import time
import unittest

from nginx_log_collector import NginxLogCollector

ERROR_LINE = (
    "2026/12/02 19:42:16 [error] 1234#1234: *7 recv() failed (104: Connection reset by peer) "
    "while reading response header from upstream"
)


def parse_error_lines_in_zone(zone_name: str, lines: list[str]) -> list[dict[str, str]]:
    """Parses as if the agent host's local time zone were `zone_name`."""
    original_zone = os.environ.get("TZ")
    os.environ["TZ"] = zone_name
    time.tzset()
    try:
        collector = NginxLogCollector.__new__(NginxLogCollector)
        return collector._parse_error_lines(lines)
    finally:
        if original_zone is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original_zone
        time.tzset()


class ErrorLogTimestampTest(unittest.TestCase):
    def test_local_time_on_a_non_utc_server_is_converted_to_utc(self) -> None:
        events = parse_error_lines_in_zone("Africa/Nairobi", [ERROR_LINE])

        self.assertEqual(events[0]["timestamp"], "2026-12-02T16:42:16+00:00")

    def test_summer_time_offset_is_applied(self) -> None:
        summer_line = ERROR_LINE.replace("2026/12/02", "2026/07/15")

        events = parse_error_lines_in_zone("Europe/Berlin", [summer_line])

        self.assertEqual(events[0]["timestamp"], "2026-07-15T17:42:16+00:00")

    def test_winter_time_offset_is_applied(self) -> None:
        events = parse_error_lines_in_zone("Europe/Berlin", [ERROR_LINE])

        self.assertEqual(events[0]["timestamp"], "2026-12-02T18:42:16+00:00")

    def test_utc_server_times_are_unchanged(self) -> None:
        events = parse_error_lines_in_zone("UTC", [ERROR_LINE])

        self.assertEqual(events[0]["timestamp"], "2026-12-02T19:42:16+00:00")

    def test_level_and_message_are_kept(self) -> None:
        events = parse_error_lines_in_zone("UTC", [ERROR_LINE])

        self.assertEqual(events[0]["level"], "error")
        self.assertTrue(events[0]["message"].startswith("recv() failed"))


if __name__ == "__main__":
    unittest.main()
