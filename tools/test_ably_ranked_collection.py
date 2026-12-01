"""Offline regression tests for the ranked agent's completion gates."""

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

SPEC = importlib.util.spec_from_file_location(
    "collector_web_agent", Path(__file__).with_name("collector_web_agent.py")
)
agent = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agent)


class RankedCollectionTests(unittest.TestCase):
    def runner(self, index=0):
        collector = SimpleNamespace(
            _web_listing_complete=True, _web_parser_drained=True, _web_detail_errors=0
        )
        runner = agent.PlatformRunner.__new__(agent.PlatformRunner)
        runner.app = SimpleNamespace(collectors={"ably": collector})
        runner.ably_cycle = {"index": index, "keywords": list(range(10)), "added": 0, "skipped": 0}
        runner.stop_requested = False
        runner.upload_state = SimpleNamespace(error="", uploads=1, added=2, skipped=3)
        runner.send_report = Mock()
        runner.finish = Mock()
        runner.start_ably_keyword = Mock()
        return runner, collector

    def test_start_next_keyword_only_after_verified_completion(self):
        runner, _ = self.runner()
        runner.advance_ably_keyword("완료")
        self.assertEqual(runner.ably_cycle["index"], 1)
        self.assertEqual(runner.ably_cycle["added"], 2)
        runner.start_ably_keyword.assert_called_once()

    def test_last_keyword_finishes_the_job(self):
        runner, _ = self.runner(9)
        runner.advance_ably_keyword("완료")
        self.assertEqual(runner.finish.call_args.args[0], "completed")
        runner.start_ably_keyword.assert_not_called()

    def test_incomplete_or_failed_keyword_does_not_advance(self):
        cases = [
            ("_web_listing_complete", False),
            ("_web_parser_drained", False),
            ("_web_detail_errors", 1),
            ("uploads", 0),
            ("error", "sheet write failed"),
        ]
        for field, value in cases:
            with self.subTest(field=field):
                runner, collector = self.runner()
                obj = collector if field.startswith("_web_") else runner.upload_state
                setattr(obj, field, value)
                runner.advance_ably_keyword("완료")
                self.assertEqual(runner.ably_cycle["index"], 0)
                self.assertEqual(runner.finish.call_args.args[0], "failed")
                runner.start_ably_keyword.assert_not_called()

    def test_cancel_does_not_advance(self):
        runner, _ = self.runner()
        runner.stop_requested = True
        runner.advance_ably_keyword("중지")
        self.assertEqual(runner.finish.call_args.args[0], "cancelled")
        runner.start_ably_keyword.assert_not_called()

    def test_ranking_requires_all_ten_unique_keywords(self):
        listing = "인기검색어\n" + "\n".join(f"{i}\n검색어{i}" for i in range(1, 11))
        self.assertEqual(agent.parse_ably_rankings(listing), [f"검색어{i}" for i in range(1, 11)])
        with self.assertRaises(RuntimeError):
            agent.parse_ably_rankings(listing.replace("검색어10", "검색어9"))


if __name__ == "__main__":
    unittest.main()
