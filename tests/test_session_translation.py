import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from ctk_app import InterpreterWindow
from interpreter import HistoryStore
from routes import SESSION_TRANSLATION_CHARS, translate_paragraph, translate_session


class SessionTranslationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE segments (
                    id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL,
                    started REAL NOT NULL, ended REAL NOT NULL,
                    source TEXT NOT NULL, target TEXT NOT NULL
                );
            """)
        self.store = HistoryStore(self.path)
        self.session_id = self.store.begin("test")

    def add(self, start, source, target=""):
        return self.store.append(self.session_id, start, start + 5, source, target)

    def translate(self, missing_only, provider):
        with patch("routes.online_client"), patch("routes.translate_text", side_effect=provider) as request:
            result = translate_session(self.store, self.session_id, ["DeepSeek"], {"deepseek_key": "fixture"},
                                       missing_only, Mock(), threading.Event())
        return result, [entry.args[3] for entry in request.call_args_list]

    def test_backfill_skips_live_paragraph_coverage_and_preserves_legacy_targets(self):
        first_id = self.add(0, "Already")
        last_id = self.add(5, "translated")
        self.store.set_segment_translation(self.session_id, 5, "现有译文", 0)
        self.add(10, "Missing one")
        self.add(15, "Old individual", "旧译文")
        self.add(20, "Missing two")
        self.add(25, "Missing three")
        self.store = HistoryStore(self.path)

        result, sent = self.translate(True, ["补译一", "补译二三"])
        self.assertTrue(result[1])
        self.assertEqual(sent, ["Missing one", "Missing two\nMissing three"])
        self.assertEqual([row[3] for row in self.store.segments(self.session_id)],
                         ["", "现有译文", "补译一", "旧译文", "", "补译二三"])
        self.assertEqual(self.store.translation_segments(self.session_id)[1][::5], (last_id, first_id))
        _, sent_again = self.translate(True, [])
        self.assertFalse(sent_again)

    def test_whole_session_replaces_translations_only_when_all_batches_succeed(self):
        self.add(0, "First", "旧译文一")
        self.add(5, "Second")
        self.add(65, "Third", "旧译文二")

        result, sent = self.translate(False, ["译文一二", RuntimeError("fixture unavailable")])
        self.assertIn("已保留原有译文", result[0])
        self.assertFalse(result[1])
        self.assertEqual(sent, ["First\nSecond", "Third"])
        self.assertEqual([row[3] for row in self.store.segments(self.session_id)], ["旧译文一", "", "旧译文二"])

        result, sent = self.translate(False, ["译文一二", "译文三"])
        self.assertTrue(result[1])
        self.assertEqual(sent, ["First\nSecond", "Third"])
        self.assertEqual([(row[2], row[3]) for row in self.store.segments(self.session_id)],
                         [("First", ""), ("Second", "译文一二"), ("Third", "译文三")])

    def test_partial_backfill_is_saved_and_retry_resumes_at_missing_batch(self):
        self.add(0, "First")
        self.add(70, "Next")
        result, _ = self.translate(True, ["第一段", RuntimeError("fixture unavailable")])
        self.assertTrue(result[1])
        self.assertIn("已保存 1/2 段", result[0])
        self.assertEqual([row[3] for row in self.store.segments(self.session_id)], ["第一段", ""])
        _, sent = self.translate(True, ["第二段"])
        self.assertEqual(sent, ["Next"])

    def test_one_long_legacy_row_is_split_and_saved_together(self):
        original = "a" * (2 * SESSION_TRANSLATION_CHARS + 1)
        self.add(0, original)
        result, sent = self.translate(True, ["甲", "乙", "丙"])
        self.assertTrue(result[1])
        self.assertEqual("".join(sent), original)
        self.assertTrue(all(len(part) <= SESSION_TRANSLATION_CHARS for part in sent))
        self.assertEqual(self.store.segments(self.session_id)[0][3], "甲\n乙\n丙")

    def test_retries_temporary_translation_failure_after_trying_the_fallback(self):
        reply = Mock()
        failure = RuntimeError("fixture rejected")
        keys = {"deepseek_key": "fixture", "kimi_key": "fixture"}
        with (
            patch("routes.translate_text", side_effect=[httpx.ReadTimeout("fixture"), failure, "译文"]) as request,
            patch("routes.time.sleep") as pause,
        ):
            self.assertEqual(translate_paragraph(None, ["DeepSeek", "Kimi 订阅"], keys, "text", None, reply), "译文")
        self.assertEqual([entry.args[1] for entry in request.call_args_list], ["DeepSeek", "Kimi 订阅", "DeepSeek"])
        pause.assert_called_once()
        reply.assert_not_called()


class BackfillRecordingTests(unittest.TestCase):
    def test_saved_backfill_appears_before_the_job_finishes_while_recording(self):
        second_started = threading.Event()
        release = threading.Event()
        requested = []

        def provider(client, name, key, source, previous):
            requested.append(source)
            if len(requested) == 1:
                return "先显示的补译"
            second_started.set()
            if not release.wait(20):
                raise AssertionError("test did not release the second request")
            return "后显示的补译"

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("ctk_app.sd.query_devices", return_value=[{"name": "Fixture", "max_input_channels": 1}]),
            patch("ctk_app.sd.RawInputStream", return_value=Mock()),
            patch("ctk_app.keyring.get_password", return_value="fixture"),
            patch("routes.online_client"),
            patch("routes.translate_text", side_effect=provider),
        ):
            store = HistoryStore(Path(directory) / "fixture.sqlite3")
            store.set_preference("overlay", "0")
            store.set_preference("capture_source", "mic")
            store.set_preference("translate_recording", "1")
            sid = store.begin("fixture")
            store.append(sid, 100, 105, "First paragraph", "")
            store.append(sid, 170, 175, "Second paragraph", "")
            store.end(sid)
            app = InterpreterWindow(store)

            def wait_for(condition):
                deadline = time.monotonic() + 10
                while not condition() and time.monotonic() < deadline:
                    app.update()
                    time.sleep(.01)
                self.assertTrue(condition())

            try:
                app.select_session(sid)
                app.toggle()
                wait_for(lambda: app.recording)
                run = app.current_run
                started = run.capture_started
                app._receive(run, ("final_pair", started, started + 1, "Pending live", "", sid, True))
                app.session_translate_btn.invoke()
                menu_items = app.row_menu.winfo_children()
                next(item for item in menu_items if item.cget("text") == "补翻未翻译").invoke()
                wait_for(second_started.is_set)
                wait_for(lambda: "先显示的补译" in app.transcript.get("1.0", "end"))
                self.assertEqual(app.translation_session, sid)
                self.assertTrue(app.recording)
                self.assertEqual(app.backfill_link.winfo_manager(), "grid")
                app.backfill_link.invoke()
                app._receive(run, ("final_pair", started + 2, started + 3, "New original", "", sid, True))
                self.assertIn("New original", app.transcript.get("1.0", "end"))

                app.toggle()
                wait_for(lambda: not app.pending_runs)
                app.toggle()
                wait_for(lambda: app.recording)
                self.assertEqual(app.current_run.session_id, sid)
                self.assertEqual(app.translation_session, sid)

                release.set()
                wait_for(lambda: app.translation_session is None)
                self.assertTrue(app.recording)
                self.assertIn("后显示的补译", app.transcript.get("1.0", "end"))
                self.assertEqual(requested, ["First paragraph", "Second paragraph"])
                self.assertEqual([row[3] for row in store.segments(sid)], ["先显示的补译", "后显示的补译", "", ""])
            finally:
                release.set()
                if app.recording or app.start_request is not None:
                    app.toggle()
                wait_for(lambda: not app.pending_runs and app.start_request is None)
                for callback in app.tk.splitlist(app.tk.call("after", "info")):
                    app.after_cancel(callback)
                app.destroy()
