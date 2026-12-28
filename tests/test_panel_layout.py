#!/usr/bin/env python3
"""Regression checks for the admin panel log layout."""
import re
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "admin" / "index.html").read_text()


def css_block(selector):
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", HTML, re.S)
    if not match:
        raise AssertionError(f"CSS block not found: {selector}")
    return match.group(1)


class PanelLayoutTests(unittest.TestCase):
    def test_regular_log_lines_scroll_instead_of_wrapping(self):
        block = css_block("pre#logs")
        self.assertIn("white-space: pre;", block)
        self.assertIn("overflow-x: auto", block)
        self.assertNotIn("white-space: pre-wrap", block)

    def test_only_agent_reply_blocks_wrap(self):
        block = css_block(".lg-agent")
        self.assertIn("white-space: pre-wrap", block)
        self.assertIn("overflow-wrap: anywhere", block)
        self.assertIn("inAgent", HTML)
        self.assertIn('class="lg-agent"', HTML)


if __name__ == "__main__":
    unittest.main()
