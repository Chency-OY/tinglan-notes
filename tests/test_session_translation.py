import json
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
from interpreter import HistoryStore, transcript_paragraphs
from routes import SESSION_TRANSLATION_CHARS, translate_paragraph, translate_segments, translate_session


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
        requested = []
        responses = iter(provider)

        def respond(client, name, key, source, previous):
            requested.append(source)
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        with (
            patch("routes.online_client"),
            patch("routes.translate_text", side_effect=respond),
            patch("routes.translate_aligned_text", side_effect=respond),
        ):
            result = translate_session(self.store, self.session_id, ["DeepSeek"], {"deepseek_key": "fixture"},
                                       missing_only, Mock(), threading.Event())
        return result, requested

    def test_backfill_skips_live_paragraph_coverage_and_preserves_legacy_targets(self):
        first_id = self.add(0, "Already")
        last_id = self.add(5, "translated")
        with self.store.connect() as db:
            db.execute("UPDATE segments SET target=?, translation_start_id=? WHERE id=?",
                       ("现有译文", first_id, last_id))
        self.add(10, "Missing one")
        self.add(15, "Old individual", "旧译文")
        self.add(20, "Missing two")
        self.add(25, "Missing three")
        self.store = HistoryStore(self.path)

        result, sent = self.translate(True, ["补译一", ("补译二", "补译三")])
        self.assertTrue(result[1])
        self.assertEqual(sent, ["Missing one", ("Missing two", "Missing three")])
        self.assertEqual([row[3] for row in self.store.segments(self.session_id)],
                         ["", "现有译文", "补译一", "旧译文", "补译二", "补译三"])
        self.assertEqual(self.store.translation_segments(self.session_id)[1][::5], (last_id, first_id))
        _, sent_again = self.translate(True, [])
        self.assertFalse(sent_again)

    def test_whole_session_replaces_translations_only_when_all_batches_succeed(self):
        self.add(0, "First", "旧译文一")
        self.add(5, "Second")
        self.add(65, "Third", "旧译文二")

        result, sent = self.translate(False, [("译文一", "译文二"), RuntimeError("fixture unavailable")])
        self.assertIn("已保留原有译文", result[0])
        self.assertFalse(result[1])
        self.assertEqual(sent, [("First", "Second"), "Third"])
        self.assertEqual([row[3] for row in self.store.segments(self.session_id)], ["旧译文一", "", "旧译文二"])

        result, sent = self.translate(False, [("译文一", "译文二"), "译文三"])
        self.assertTrue(result[1])
        self.assertEqual(sent, [("First", "Second"), "Third"])
        self.assertEqual([(row[2], row[3]) for row in self.store.segments(self.session_id)],
                         [("First", "译文一"), ("Second", "译文二"), ("Third", "译文三")])

    def test_partial_backfill_is_saved_and_retry_resumes_at_missing_batch(self):
        self.add(0, "First")
        self.add(70, "Next")
        result, _ = self.translate(True, ["第一段", RuntimeError("fixture unavailable")])
        self.assertTrue(result[1])
        self.assertIn("已保存 1 段", result[0])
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


class AlignedResponseTests(unittest.TestCase):
    def test_segment_ids_bind_translations_even_when_the_provider_reorders_them(self):
        requests = []

        def reply(request):
            messages = json.loads(request.content)["messages"]
            requests.append(json.loads(messages[-1]["content"]))
            reply = [{"id": 2, "translation": "第二段。"}, {"id": 1, "translation": "第一段。"}]
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

        with httpx.Client(transport=httpx.MockTransport(reply)) as client:
            translated = translate_segments(client, ["DeepSeek"], {"deepseek_key": "fixture"},
                                            ("One.", "Two."), ("Earlier.", "上一段。"), Mock())
        self.assertEqual(translated, ("第一段。", "第二段。"))
        self.assertEqual(requests[0]["segments"], [{"id": 1, "text": "One."}, {"id": 2, "text": "Two."}])

    def test_malformed_batch_is_translated_individually_instead_of_guessing(self):
        requests = []

        def reply(request):
            source = json.loads(request.content)["messages"][-1]["content"]
            requests.append(source)
            if len(requests) == 1:
                target = '[{"id": 1, "translation": "重复"}, {"id": 1, "translation": "错误"}]'
            else:
                target = {"One.": "第一段。", "Two.": "第二段。"}[source]
            return httpx.Response(200, json={"choices": [{"message": {"content": target}}]})

        with httpx.Client(transport=httpx.MockTransport(reply)) as client:
            translated = translate_segments(client, ["DeepSeek"], {"deepseek_key": "fixture"},
                                            ("One.", "Two."), None, Mock())
        self.assertEqual(translated, ("第一段。", "第二段。"))
        self.assertEqual(requests[1:], ["One.", "Two."])


class ReadingParagraphTests(unittest.TestCase):
    def test_old_merged_translation_follows_all_its_english_fragments(self):
        rows = [
            (1, 100, 106, "Sometimes my friends", "", 1),
            (2, 106, 114, "ask this question.", "", 2),
            (3, 114, 122, "When will you retire?", "有时朋友会问。\n你什么时候退休？", 1),
            (4, 122, 129, "This part is still being translated.", "", 4),
        ]
        paragraphs = transcript_paragraphs(rows)
        self.assertEqual([p.segment_ids for p in paragraphs], [(1, 2, 3), (4,)])
        self.assertEqual(paragraphs[0].lines(), [
            ("Sometimes my friends ask this question. When will you retire?", "original"),
            ("有时朋友会问。你什么时候退休？", "translation"),
        ])
        self.assertEqual(paragraphs[1].lines(), [("This part is still being translated.", "original")])

    def test_short_paired_fragments_are_read_together_and_gaps_start_a_new_paragraph(self):
        rows = [
            (1, 100, 106, "Good morning.", "早上好。", 1),
            (2, 106, 113, "Thanks for coming.", "感谢各位到场。", 2),
            (3, 121, 126, "Let's start.", "我们开始吧。", 3),
        ]
        paragraphs = transcript_paragraphs(rows)
        self.assertEqual([p.segment_ids for p in paragraphs], [(1, 2), (3,)])
        self.assertEqual(paragraphs[0].lines(), [
            ("Good morning. Thanks for coming.", "original"), ("早上好。感谢各位到场。", "translation"),
        ])


class BackfillRecordingTests(unittest.TestCase):
    def test_saved_backfill_appears_before_the_job_finishes_while_recording(self):
        second_started = threading.Event()
        release = threading.Event()
        requested = []

        def provider(client, name, key, source, previous):
            requested.append(source)
            if len(requested) == 1:
                return ("先显示的补译", "Follow the second point")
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
            patch("routes.translate_aligned_text", side_effect=provider),
        ):
            store = HistoryStore(Path(directory) / "fixture.sqlite3")
            store.set_preference("overlay", "0")
            store.set_preference("capture_source", "mic")
            store.set_preference("translate_recording", "1")
            sid = store.begin("fixture")
            store.append(sid, 100, 105, "First paragraph", "")
            store.append(sid, 105, 110, "对应中文在下面", "")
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
                rendered = app.transcript.get("1.0", "end")
                self.assertIn("First paragraph\n先显示的补译", rendered)
                self.assertIn("Follow the second point\n对应中文在下面", rendered)
                self.assertEqual(app.backfill_link.winfo_manager(), "grid")
                app.backfill_link.invoke()
                app._receive(run, ("final_pair", started + 2, started + 3, "New original", "", sid, True))
                app._receive(run, ("translations", ((started + 2, "实时译文"),)))
                self.assertIn("New original\n实时译文", app.transcript.get("1.0", "end"))

                app.toggle()
                wait_for(lambda: not app.pending_runs)
                app.toggle()
                wait_for(lambda: app.recording)
                self.assertEqual(app.current_run.session_id, sid)
                self.assertEqual(app.translation_session, sid)

                release.set()
                wait_for(lambda: app.translation_session is None)
                self.assertTrue(app.recording)
                self.assertIn("Second paragraph\n后显示的补译", app.transcript.get("1.0", "end"))
                self.assertEqual(requested, [("First paragraph", "对应中文在下面"), "Second paragraph"])
                self.assertEqual([row[3] for row in store.segments(sid)],
                                 ["先显示的补译", "Follow the second point", "后显示的补译", "", "实时译文"])
                app.select_session(sid)
                rendered = app.transcript.get("1.0", "end")
                self.assertIn("First paragraph\n先显示的补译", rendered)
                self.assertIn("Follow the second point\n对应中文在下面", rendered)
                self.assertNotRegex(rendered, r"\b\d\d:\d\d:\d\d\b")
                self.assertNotIn("译文 ·", rendered)

                export_dir = Path(directory) / "导出"
                app.export_folder.set(str(export_dir))
                app.toggle_export()
                app.export()
                files = list(export_dir.iterdir())
                self.assertEqual(len(files), 1)
                self.assertEqual(files[0].suffix, ".txt")
                exported = files[0].read_text(encoding="utf-8-sig")
                self.assertIn("First paragraph\n先显示的补译", exported)
                self.assertIn("Follow the second point\n对应中文在下面", exported)
                self.assertIn("New original\n实时译文", exported)
                self.assertIn("结束：进行中", exported)
                body = exported.split("\n\n", 1)[1]
                self.assertNotRegex(body, r"\b\d\d:\d\d:\d\d\b")
                self.assertNotIn("译文 ·", body)
            finally:
                release.set()
                if app.recording or app.start_request is not None:
                    app.toggle()
                wait_for(lambda: not app.pending_runs and app.start_request is None)
                for callback in app.tk.splitlist(app.tk.call("after", "info")):
                    app.after_cancel(callback)
                app.destroy()
