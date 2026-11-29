# -*- coding: utf-8 -*-
"""Offline contract tests for ABLY top-ten extraction and cycle state."""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_web_agent as agent


class AblyRankedCycleTest(unittest.TestCase):
    def test_ranked_labels_are_not_guessed(self):
        sample = "검색\n인기 검색어\n" + "\n".join(f"{i}\n키워드{i}" for i in range(1, 11))
        self.assertEqual(agent.parse_ably_rankings(sample), [f"키워드{i}" for i in range(1, 11)])
        with self.assertRaises(RuntimeError):
            agent.parse_ably_rankings("추천 검색어\n1\n원피스\n2\n가방")

    def test_reject_duplicate_or_missing_rank(self):
        sample = "실시간 검색어\n" + "\n".join(f"{i}\n동일어" for i in range(1, 11))
        with self.assertRaises(RuntimeError):
            agent.parse_ably_rankings(sample)

    def test_resume_state_round_trip(self):
        original = agent.ABLY_CYCLE_PATH
        with tempfile.TemporaryDirectory() as directory:
            try:
                agent.ABLY_CYCLE_PATH = Path(directory) / "cycle.json"
                state = {"date": "2026-11-25", "mode": "manual",
                         "keywords": [str(i) for i in range(10)], "next_index": 4}
                agent.write_ably_cycle(state)
                self.assertEqual(agent.read_ably_cycle(), state)
            finally:
                agent.ABLY_CYCLE_PATH = original

    def test_keyword_url_is_encoded(self):
        self.assertEqual(agent.ably_keyword_url("겨울 패딩"),
                         "https://mobile.a-bly.com/search/search-result?query=%EA%B2%A8%EC%9A%B8+%ED%8C%A8%EB%94%A9&search_type=POPULAR")


class BatchResumeTests(unittest.TestCase):
    def make_runner(self):
        engine = SimpleNamespace(
            _read_hook_urls=lambda: {"https://m.a-bly.com/goods/1", "https://m.a-bly.com/goods/2"},
            _read_cdp_goods_urls=lambda: {"https://m.a-bly.com/goods/2"},
            parsed_rows=[], urls=set(), start=Mock(), stop=Mock(), worker=None)
        app = SimpleNamespace(
            namespaces={}, collectors={"ably": engine},
            _status_text=lambda _: "URL 10개 / 파싱 10개")
        runner = agent.PlatformRunner(app, "ably")
        runner.active = {"id": "job-1", "platform": "ably",
                         "settings": {"url": agent.ABLY_RANK_URL,
                                      "limit": 3000, "ablyTop10": True,
                                      "ablyUnlimited": True}}
        runner.ably_cycle = {
            "date": "2026-11-25", "mode": "manual",
            "keywords": [f"키워드{i}" for i in range(1, 11)],
            "next_index": 0, "completed": [], "failures": [],
            "processed_urls": {}, "retry_count": 0}
        return runner, engine

    def test_same_day_only_resumes_unfinished_ranking(self):
        runner, _ = self.make_runner()
        self.assertTrue(agent.ably_has_unfinished_cycle(runner.ably_cycle, "2026-11-25"))
        self.assertFalse(agent.ably_has_unfinished_cycle(runner.ably_cycle, "2026-11-26"))
        runner.ably_cycle["next_index"] = 10
        self.assertFalse(agent.ably_has_unfinished_cycle(runner.ably_cycle, "2026-11-25"))

    def test_new_day_fetches_fresh_top10_and_starts_first_rank(self):
        runner, _ = self.make_runner()
        yesterday = dict(runner.ably_cycle, next_index=3,
                         processed_urls={"2": ["https://m.a-bly.com/goods/1"]})
        fresh = [f"신규검색어{i}" for i in range(1, 11)]
        with patch.object(agent, "ably_today", return_value="2026-11-26"), \
             patch.object(agent, "read_ably_cycle", return_value=yesterday), \
             patch.object(agent, "get_ably_top10", return_value=fresh) as ranking, \
             patch.object(agent, "write_ably_cycle") as saved, \
             patch.object(runner, "start_ably_keyword") as start:
            runner.start_job(dict(runner.active))
        ranking.assert_called_once()
        saved.assert_called_once()
        self.assertEqual(runner.ably_cycle["date"], "2026-11-26")
        self.assertEqual(runner.ably_cycle["keywords"], fresh)
        self.assertEqual(runner.ably_cycle["next_index"], 0)
        self.assertEqual(runner.ably_cycle["processed_urls"], {})
        start.assert_called_once()

    def test_same_day_restart_reuses_checkpoint_without_rank_refresh(self):
        runner, _ = self.make_runner()
        saved_cycle = dict(runner.ably_cycle, next_index=3)
        with patch.object(agent, "ably_today", return_value="2026-11-25"), \
             patch.object(agent, "read_ably_cycle", return_value=saved_cycle), \
             patch.object(agent, "get_ably_top10") as ranking, \
             patch.object(agent, "write_ably_cycle") as saved, \
             patch.object(runner, "start_ably_keyword") as start:
            runner.start_job(dict(runner.active))
        ranking.assert_not_called()
        saved.assert_not_called()
        self.assertEqual(runner.ably_cycle["next_index"], 3)
        start.assert_called_once()

    def test_failed_next_day_rank_lookup_keeps_prior_checkpoint(self):
        runner, _ = self.make_runner()
        old_cycle = dict(runner.ably_cycle, next_index=3)
        with patch.object(agent, "ably_today", return_value="2026-11-26"), \
             patch.object(agent, "read_ably_cycle", return_value=old_cycle), \
             patch.object(agent, "get_ably_top10", side_effect=RuntimeError("순위 조회 실패")), \
             patch.object(agent, "write_ably_cycle") as saved, \
             patch.object(runner, "start_ably_keyword") as start:
            runner.start_job(dict(runner.active))
        saved.assert_not_called()
        start.assert_not_called()
        self.assertIsNone(runner.snapshot())

    def test_reader_filter_skips_successfully_saved_goods(self):
        _, engine = self.make_runner()
        agent.install_ably_url_filter(engine)
        engine._ably_skip_urls = {"https://m.a-bly.com/goods/1"}
        self.assertEqual(engine._read_hook_urls(), {"https://m.a-bly.com/goods/2"})
        self.assertEqual(engine._read_cdp_goods_urls(), {"https://m.a-bly.com/goods/2"})
        agent.install_ably_url_filter(engine)
        self.assertEqual(len(engine._read_hook_urls()), 2)

    def test_top10_keyword_uses_3000_url_target(self):
        runner, engine = self.make_runner()
        with patch.object(agent, "apply_settings") as settings:
            runner.start_ably_keyword()
        self.assertEqual(settings.call_args.args[2]["limit"], 3000)
        engine.start.assert_called_once()

    def test_3000_urls_finish_rank_after_parsing_and_upload(self):
        runner, engine = self.make_runner()
        engine.urls = {f"https://m.a-bly.com/goods/{i}" for i in range(1, 3001)}
        engine.parsed_rows = [{"URL": url} for url in engine.urls]
        engine.queue = SimpleNamespace(unfinished_tasks=0)
        runner.upload_state.uploads = 1
        runner.upload_state.added = 20
        with patch.object(agent, "write_ably_cycle") as saved, patch.object(runner, "restart_ably_keyword") as restart:
            runner.advance_ably_keyword("완료")
        self.assertEqual(runner.ably_cycle["next_index"], 1)
        self.assertEqual(runner.ably_cycle["completed"], [1])
        restart.assert_called_once()
        saved.assert_called()

    def test_resume_only_collects_remaining_urls(self):
        runner, engine = self.make_runner()
        runner.ably_cycle["processed_urls"]["0"] = [
            f"https://m.a-bly.com/goods/{i}" for i in range(1, 201)]
        with patch.object(agent, "apply_settings") as settings:
            runner.start_ably_keyword()
        self.assertEqual(settings.call_args.args[2]["limit"], 2800)
        self.assertEqual(len(engine._ably_skip_urls), 200)

    def test_parser_pending_does_not_advance_keyword(self):
        runner, engine = self.make_runner()
        engine.urls = {f"https://m.a-bly.com/goods/{i}" for i in range(1, 3001)}
        engine.parsed_rows = [{"URL": "https://m.a-bly.com/goods/1"}]
        engine.queue = SimpleNamespace(unfinished_tasks=2999)
        runner.upload_state.uploads = 1
        with patch.object(agent, "write_ably_cycle"), patch.object(runner, "restart_ably_keyword") as restart:
            runner.advance_ably_keyword("완료")
        self.assertEqual(runner.ably_cycle["next_index"], 0)
        self.assertEqual(runner.ably_cycle["processed_urls"]["0"], ["https://m.a-bly.com/goods/1"])
        restart.assert_called_once()

    def test_stop_keeps_incomplete_rank_for_later_resume(self):
        runner, engine = self.make_runner()
        engine.urls = {"https://m.a-bly.com/goods/11", "https://m.a-bly.com/goods/12"}
        engine.parsed_rows = [{"URL": "https://m.a-bly.com/goods/11"}]
        runner.upload_state.uploads = 1
        runner.stop_requested = True
        cycle = runner.ably_cycle
        with patch.object(agent, "write_ably_cycle"):
            runner.advance_ably_keyword()
        self.assertEqual(cycle["next_index"], 0)
        self.assertEqual(cycle["processed_urls"]["0"], ["https://m.a-bly.com/goods/11"])
        self.assertIsNone(runner.snapshot())
        statuses = [x["payload"]["status"] for x in list(runner.outgoing.queue) if x["terminal"]]
        self.assertEqual(statuses, ["cancelled"])

    def test_missing_upload_is_retried_and_not_mistaken_for_completed(self):
        runner, engine = self.make_runner()
        engine.urls = {"https://m.a-bly.com/goods/1"}
        engine.parsed_rows = []
        with patch.object(agent, "write_ably_cycle"), patch.object(runner, "restart_ably_keyword") as restart:
            runner.advance_ably_keyword("완료")
        self.assertEqual(runner.ably_cycle["next_index"], 0)
        self.assertEqual(runner.ably_cycle["retry_count"], 1)
        restart.assert_called_once()

    def test_url_completion_closes_only_list_and_preserves_guide_until_upload(self):
        listing, guide = SimpleNamespace(quit=Mock()), SimpleNamespace(quit=Mock())
        engine = SimpleNamespace(list_driver=listing, guide_driver=guide,
                                 queue=SimpleNamespace(unfinished_tasks=230),
                                 stop_evt=SimpleNamespace(is_set=lambda: False),
                                 _shutdown_browsers=Mock())
        namespace = {"print": Mock(), "upload_dataframe_to_gsheet": Mock()}
        app = SimpleNamespace(namespaces={"ably": namespace}, collectors={"ably": engine})
        state = agent.UploadState(Mock())
        agent.install_upload_tracking(app, state)
        namespace["print"]("[수집] URL 수집 스레드 종료. 남은 230개 항목 처리 중...")
        listing.quit.assert_called_once()
        guide.quit.assert_not_called()
        self.assertIsNone(engine.list_driver)
        self.assertIs(engine.guide_driver, guide)
        self.assertEqual(state.phase, "parsing")
        self.assertEqual(state.uploads, 0)

        # Premature export must not kill the guide browser.
        with self.assertRaisesRegex(RuntimeError, "파싱 대기열 230건 미완료"):
            namespace["upload_dataframe_to_gsheet"]([{"상호": "A"}])
        engine._shutdown_browsers.assert_not_called()
        guide.quit.assert_not_called()

    def test_parser_fully_drained_allows_final_guide_shutdown_and_upload(self):
        listing, guide = SimpleNamespace(quit=Mock()), SimpleNamespace(quit=Mock())
        engine = SimpleNamespace(list_driver=listing, guide_driver=guide,
                                 queue=SimpleNamespace(unfinished_tasks=0),
                                 stop_evt=SimpleNamespace(is_set=lambda: False),
                                 _shutdown_browsers=Mock())
        namespace = {"print": Mock(), "upload_dataframe_to_gsheet": Mock()}
        app = SimpleNamespace(namespaces={"ably": namespace}, collectors={"ably": engine})
        state = agent.UploadState(Mock())
        agent.install_upload_tracking(app, state)
        with patch.object(agent, "append_unique_ably", return_value=(2, 0)) as upload:
            namespace["upload_dataframe_to_gsheet"]([{"상호": "A"}])
        engine._shutdown_browsers.assert_called_once()
        upload.assert_called_once()
        self.assertEqual(state.uploads, 1)
        self.assertEqual(state.phase, "uploaded")

    def test_memory_guard_does_not_stop_active_parser(self):
        runner, engine = self.make_runner()
        runner.upload_state.phase = "parsing"
        runner.started_at = 1
        runner.ably_last_change = 1
        runner.ably_last_memory_check = 0
        with patch.object(agent, "ably_memory_pressure", return_value="Chrome 메모리 한계 근접"), \
             patch.object(agent.time, "monotonic", return_value=500):
            runner.check_ably_resources("URL 3000개 / 파싱 1200개")
        engine.stop.assert_not_called()
        self.assertIsNone(runner.ably_auto_stop_reason)


    def test_embedded_exporters_are_sheet_only(self):
        """Cover all four legacy embedded script patch points without GUI imports."""
        samples = {
            "ABLY_SOURCE": """class FakeCollector:
    def export_excel(self, auto=False):
        df.to_excel("Desktop.xlsx", index=False)
    def on_close(self):
        pass
""",
            "KR4910_SOURCE": """class FakeCollector:
    def export_excel(self, auto=False):
        excel_df.to_excel("Desktop.xlsx", index=False)
    def on_close(self):
        pass
""",
            "ZIGZAG_SOURCE": """class FakeCollector:
    def save_to_excel(self):
        wb.save("Desktop.xlsx")

# ===== run =====
""",
            "DOMEGGOOK_SOURCE": """class FakeCollector:
    def save_to_excel(self, keyword=None):
        df.to_excel("Desktop.xlsx", index=False)
""",
        }
        module = SimpleNamespace(**samples)
        agent.patch_legacy_sheet_exports(module)
        for name in samples:
            source = getattr(module, name)
            self.assertNotIn(".to_excel(", source)
            self.assertNotIn("wb.save(", source)
            self.assertIn("upload_", source)
            compile(source, name, "exec")

    def test_failed_snapshot_moves_off_desktop_and_success_cleans_up(self):
        original = agent.CONFIG_PATH
        with tempfile.TemporaryDirectory() as folder:
            try:
                agent.CONFIG_PATH = Path(folder) / "NanaCollector" / "agent.json"
                rows = [{"상호": "테스트", "전화번호": "01012345678"}]
                pending = agent.stage_sheet_backup("ably", rows)
                self.assertIn("pending_uploads", str(pending))
                self.assertTrue(pending.exists())
                agent.clear_pending_upload(pending)
                self.assertFalse(pending.exists())
                pending = agent.stage_sheet_backup("4910", rows)
                failed = agent.preserve_failed_upload(pending)
                self.assertEqual(failed.parent.name, "failed_uploads")
                self.assertTrue(failed.is_file())
                record = agent.json.loads(failed.read_text(encoding="utf-8"))
                self.assertEqual(record["rows"][0]["전화번호"], "01012345678")
            finally:
                agent.CONFIG_PATH = original

    def test_pending_files_from_previous_crash_are_preserved(self):
        original = agent.CONFIG_PATH
        with tempfile.TemporaryDirectory() as folder:
            try:
                agent.CONFIG_PATH = Path(folder) / "NanaCollector" / "agent.json"
                pending = agent.stage_sheet_backup("ably", [{"상호": "보관"}])
                agent.recover_abandoned_uploads()
                self.assertFalse(pending.exists())
                preserved = agent.CONFIG_PATH.parent / "failed_uploads" / pending.name
                self.assertTrue(preserved.is_file())
            finally:
                agent.CONFIG_PATH = original

    def test_all_platforms_upload_directly_without_desktop_file(self):
        original = agent.CONFIG_PATH
        with tempfile.TemporaryDirectory() as folder:
            try:
                agent.CONFIG_PATH = Path(folder) / "NanaCollector" / "agent.json"
                engines = {}
                namespaces = {}
                for platform in ("ably", "4910", "zigzag", "domeggook"):
                    engine = SimpleNamespace(_shutdown_browsers=Mock(),
                                             queue=SimpleNamespace(unfinished_tasks=0),
                                             stop_evt=SimpleNamespace(is_set=lambda: False))
                    engines[platform] = engine
                    namespaces[platform] = {
                        "print": Mock(),
                        "upload_dataframe_to_gsheet" if platform == "ably" else
                        "upload_dataframe_to_gsheet_4910" if platform == "4910" else
                        "upload_to_gsheet": Mock(return_value=(1, 0, 0) if platform == "4910"
                                                   else (1, 0) if platform == "domeggook" else 1),
                    }
                app = SimpleNamespace(namespaces=namespaces, collectors=engines)
                for platform, namespace in namespaces.items():
                    tracked = SimpleNamespace(namespaces={platform: namespace}, collectors=engines)
                    state = agent.UploadState(Mock())
                    agent.install_upload_tracking(tracked, state)
                    if platform == "ably":
                        with patch.object(agent, "append_unique_ably", return_value=(1, 0)):
                            namespace["upload_dataframe_to_gsheet"]([{"상호": "A"}])
                    elif platform == "4910":
                        namespace["upload_dataframe_to_gsheet_4910"]([{"상호": "A"}])
                    elif platform == "zigzag":
                        namespace["upload_to_gsheet"]([{"업체명": "A"}], Mock())
                    else:
                        namespace["upload_to_gsheet"]([{"공급사명": "A"}], "batch-marker")
                    self.assertEqual(state.uploads, 1, platform)
                self.assertEqual(list((agent.CONFIG_PATH.parent / "pending_uploads").glob("*.json")), [])
                self.assertFalse((agent.CONFIG_PATH.parent / "failed_uploads").exists())
            finally:
                agent.CONFIG_PATH = original

    def test_zigzag_silent_sheet_failure_retains_backup(self):
        original = agent.CONFIG_PATH
        with tempfile.TemporaryDirectory() as folder:
            try:
                agent.CONFIG_PATH = Path(folder) / "NanaCollector" / "agent.json"
                namespace = {"print": Mock()}
                def caught_failure(data, log):
                    log("[GSHEET] ⚠️ 업로드 실패: 오류")
                    return 0
                namespace["upload_to_gsheet"] = caught_failure
                app = SimpleNamespace(namespaces={"zigzag": namespace},
                                      collectors={"zigzag": SimpleNamespace()})
                state = agent.UploadState(Mock())
                agent.install_upload_tracking(app, state)
                with self.assertRaises(RuntimeError):
                    namespace["upload_to_gsheet"]([{"업체명": "A"}], Mock())
                self.assertEqual(state.uploads, 0)
                self.assertEqual(len(list((agent.CONFIG_PATH.parent / "failed_uploads").glob("*.json"))), 1)
            finally:
                agent.CONFIG_PATH = original

    def test_memory_stop_issues_graceful_engine_stop(self):
        runner, engine = self.make_runner()
        runner.started_at = 1
        runner.ably_last_change = 1
        runner.ably_last_memory_check = 0
        with patch.object(agent, "ably_memory_pressure", return_value="Chrome 메모리 한계 근접"), \
             patch.object(agent.time, "monotonic", return_value=500):
            runner.check_ably_resources("URL 10개")
        engine.stop.assert_called_once()
        self.assertIn("Chrome 메모리", runner.ably_auto_stop_reason)



if __name__ == "__main__":
    unittest.main()
