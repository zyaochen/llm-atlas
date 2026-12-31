#!/usr/bin/env python3
"""Unit tests for llm-atlas tools/check_book.py."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_book  # noqa: E402


class TestCheckBook(unittest.TestCase):
    def setUp(self) -> None:
        cfg = json.loads(check_book.CONFIG.read_text(encoding="utf-8"))
        check_book.configure(cfg)

    def test_configure_loads_llm_atlas(self) -> None:
        self.assertEqual(check_book.PREFIX, "LLM")
        self.assertEqual(check_book.INDEX_STAGE, "总览")
        self.assertIn("系统", check_book.STAGES)
        self.assertTrue(check_book.LIMITS["allow_legacy_jpg"])

    def test_strip_code_preserves_lines(self) -> None:
        src = "a\n```python\n# fake\n```\nb\n"
        out = check_book.strip_code(src)
        self.assertEqual(len(out.splitlines()), 5)
        self.assertNotIn("# fake", out)

    def test_hygiene_catches_home_path_and_internal_domain(self) -> None:
        errs = check_book.hygiene_checks(
            "see /Users/alice/foo and https://x.bytedance.net/a",
            "see /Users/alice/foo and https://x.bytedance.net/a",
        )
        self.assertEqual(len(errs), 2)

    def test_real_repo_passes_all(self) -> None:
        rc = check_book.main(["--all"])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
