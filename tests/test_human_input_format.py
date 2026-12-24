#!/usr/bin/env python3
"""The task manager reads answers written by the router bridges and by older hosts."""

import unittest

from taskmanager import _human_input_text


class TestHumanInputFormat(unittest.TestCase):
    def test_bridge_json_lines_are_joined_in_order(self):
        raw = (
            '{"timestamp": "2026-12-24T10:00:00Z", "text": "Use PostgreSQL"}\n'
            '{"timestamp": "2026-12-24T10:05:00Z", "text": "Region: eu-west-1"}\n'
        )
        self.assertEqual(_human_input_text(raw), "Use PostgreSQL\nRegion: eu-west-1")

    def test_plain_text_is_kept_verbatim(self):
        raw = "Use PostgreSQL, and Bob's API key comes later.\n"
        self.assertEqual(_human_input_text(raw), "Use PostgreSQL, and Bob's API key comes later.")

    def test_mixed_content_falls_back_to_plain_text(self):
        raw = '{"text": "first"}\nplain second line\n'
        self.assertEqual(_human_input_text(raw), raw.strip())

    def test_json_without_text_field_is_plain_text(self):
        raw = '{"answer": "yes"}\n'
        self.assertEqual(_human_input_text(raw), raw.strip())

    def test_empty_file_gives_empty_text(self):
        self.assertEqual(_human_input_text("\n\n"), "")


if __name__ == "__main__":
    unittest.main()
