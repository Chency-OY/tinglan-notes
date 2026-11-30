import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import routes
from ctk_app import InterpreterWindow
from interpreter import HistoryStore, SAMPLE_RATE


class PauseDuringUploadTests(unittest.TestCase):
    def test_capture_pause_and_resume_while_first_request_is_blocked(self):
        entered, release, second_ready = (threading.Event() for _ in range(3))
        cut = []
        uploads = []
        original_batches = routes.speech_batches
        def observe_batches(run):
            for pcm, offset in original_batches(run):
                cut.append(pcm)
                if len(cut) == 2:
                    second_ready.set()
                yield pcm, offset
        def translate(client, providers, keys, source, previous, notify):
            uploads.append(source)
            if len(uploads) == 1:
                entered.set()
                if not release.wait(12):
                    raise TimeoutError("test upload")
            return f"课堂 {len(uploads)}"

        with tempfile.TemporaryDirectory() as tmp, patch("ctk_app.sd.query_devices", return_value=[
                {"name":"Test input","max_input_channels":1}]), patch("ctk_app.keyring.get_password",return_value="fixture"), \
                patch("ctk_app.sd.RawInputStream", side_effect=lambda **kw: Mock()), \
                patch("routes.speech_batches", side_effect=observe_batches), \
                patch("routes.online_client"), patch("routes.TRANSLATION_IDLE", .05), \
                patch("routes.deepseek_transcript", side_effect=["Class 1", "Class 2", "Class 3"]), \
                patch("routes.translate_paragraph", side_effect=translate), patch("routes.webrtcvad.Vad") as vad:
            vad.return_value.is_speech.side_effect = lambda frame, rate: frame.startswith(b"B")
            db = HistoryStore(Path(tmp) / "test.db")
            db.set_preference("capture_source", "mic")
            db.set_preference("priority", "腾讯云|Kimi 订阅|DeepSeek")
            db.set_preference("translation_cadence", "腾讯云 实时")
            app = InterpreterWindow(db)
            self.assertEqual(app.priority, ["Kimi 订阅", "DeepSeek"])

            def wait_for(check):
                limit = time.monotonic() + 10
                while not check() and time.monotonic() < limit:
                    app.update()
                    time.sleep(.01)
                self.assertTrue(check())
            try:
                app.toggle()
                wait_for(lambda: app.recording)
                run = app.current_run
                sid = run.session_id
                self.assertEqual(run.active_routes, ["Kimi 订阅", "DeepSeek"])
                silence = bytes(2*SAMPLE_RATE)
                speech = b"B\x01"*SAMPLE_RATE
                weak = b"a\x00"*SAMPLE_RATE  # The detector misses this quiet second.
                run.capture(speech + silence, 0, None, None)
                wait_for(entered.is_set)
                run.capture(weak + speech + silence, 0, None, None)
                wait_for(second_ready.is_set)
                self.assertTrue(app.recording)
                self.assertEqual(cut, [speech + silence, weak + speech + silence])
                app.orb.invoke()
                self.assertFalse(app.recording)
                self.assertIsNone(app.stream)
                self.assertTrue(app.orb.enabled)
                self.assertIn("已暂停",app.status.get())
                self.assertIsNotNone(db.session(sid)[2])
                app.orb.invoke()
                wait_for(lambda: app.recording)
                self.assertIsNone(db.session(sid)[2])
                later = app.current_run
                self.assertIsNot(run, later)
                later.capture(speech,0,None,None)
                release.set()
                wait_for(run.saved.is_set)
                self.assertTrue(app.recording)
                self.assertIs(app.current_run,later)
                app.toggle()
                wait_for(lambda: not app.pending_runs)
                self.assertEqual(uploads,["Class 1", "Class 2", "Class 3"])
                self.assertEqual([r[2] for r in db.segments(sid)],["Class 1","Class 2","Class 3"])
                self.assertTrue(app.transcript.tag_ranges("english"))
                self.assertEqual(app.transcript.tag_cget("original","font"),app.transcript.tag_cget("translation","font"))
                self.assertGreater(int(app.tk.splitlist(app.transcript.tag_cget("english","font"))[1]),
                                   int(app.tk.splitlist(app.transcript.tag_cget("original","font"))[1]))
            finally:
                release.set()
                if app.recording or app.start_request is not None:
                    app.toggle()
                wait_for(lambda: not app.pending_runs and app.start_request is None)
                for callback in app.tk.splitlist(app.tk.call("after", "info")):
                    app.after_cancel(callback)
                app.destroy()


    def test_start_new_session_and_save_local_transcript_without_credentials(self):
        cases = ((False, None), (True, None), (True, OSError("credentials unavailable")))
        for translation_requested, credential_error in cases:
            with self.subTest(translation_requested=translation_requested, credential_error=credential_error):
                with (tempfile.TemporaryDirectory() as tmp,
                      patch("ctk_app.sd.query_devices", return_value=[{"name": "Test input", "max_input_channels": 1}]),
                      patch("ctk_app.sd.RawInputStream", return_value=Mock()),
                      patch("ctk_app.keyring.get_password", return_value=None, side_effect=credential_error) as keys,
                      patch("routes.local_transcript", return_value="本地笔记"),
                      patch("routes.translate_paragraph") as translate,
                      patch("routes.webrtcvad.Vad") as vad):
                    vad.return_value.is_speech.side_effect = lambda frame, rate: any(frame)
                    db = HistoryStore(Path(tmp) / "test.db")
                    db.set_preference("capture_source", "mic")
                    db.set_preference("translate_recording", str(int(translation_requested)))
                    app = InterpreterWindow(db)

                    def wait_for(condition):
                        deadline = time.monotonic() + 5
                        while not condition() and time.monotonic() < deadline:
                            app.update()
                            time.sleep(.01)
                        self.assertTrue(condition(), app.status.get())

                    try:
                        app.orb.invoke()
                        wait_for(lambda: app.recording)
                        run = app.current_run
                        self.assertEqual(db.session(run.session_id)[3], "本地转写")
                        self.assertEqual(keys.called, translation_requested)
                        self.assertEqual("翻译密钥不可用" in app.status.get(), translation_requested)
                        self.assertFalse(run.translation_enabled)
                        run.capture(b"B\x01" * SAMPLE_RATE, 0, None, None)
                        app.orb.invoke()
                        wait_for(run.saved.is_set)
                        self.assertEqual([row[2:] for row in db.segments(run.session_id)], [("本地笔记", "")])
                        translate.assert_not_called()
                    finally:
                        if app.recording:
                            app.toggle()
                        app.close_overlay()
                        for callback in app.tk.splitlist(app.tk.call("after", "info")):
                            app.after_cancel(callback)
                        app.destroy()

    @unittest.skipUnless(sys.platform == "win32", "Windows system audio options")
    def test_recording_switches_keep_session_and_restore_previous_source_on_failure(self):
        with (tempfile.TemporaryDirectory() as folder,
              patch("ctk_app.sd.query_devices", return_value=[{"name": "Test input", "max_input_channels": 1}]),
              patch("ctk_app.sd.RawInputStream", side_effect=lambda **kw: Mock()) as microphone,
              patch("ctk_app.keyring.get_password", return_value="fixture"),
              patch("system_audio.SystemAudioStream", side_effect=lambda callback: Mock()) as system,
              patch("system_audio.MixedAudioStream", side_effect=OSError("device busy")),
              patch("routes.online_client"),
              patch("routes.deepseek_transcript", return_value="第二段"),
              patch("routes.translate_paragraph", return_value="Second segment"),
              patch("routes.local_transcript", return_value="第一段"),
              patch("routes.webrtcvad.Vad") as vad):
            vad.return_value.is_speech.side_effect = lambda frame, rate: any(frame)
            db = HistoryStore(Path(folder) / "test.db")
            db.set_preference("capture_source", "mic")
            db.set_preference("translate_recording", "0")
            app = InterpreterWindow(db)

            def wait_for(condition):
                deadline = time.monotonic() + 5
                while not condition() and time.monotonic() < deadline:
                    app.update()
                    time.sleep(.01)
                self.assertTrue(condition(), app.status.get())

            try:
                app.orb.invoke()
                wait_for(lambda: app.recording)
                first = app.current_run
                sid = first.session_id
                first.capture(b"B\x01" * SAMPLE_RATE, 0, None, None)
                app.mode_control.invoke()
                wait_for(lambda: app.recording and app.current_run is not first)
                second = app.current_run
                self.assertTrue(second.translation_enabled)
                second.capture(b"B\x01" * SAMPLE_RATE, 0, None, None)
                self.assertEqual(second.session_id, sid)
                self.assertEqual(microphone.call_count, 2)

                app._set_capture_source("系统声音")
                wait_for(lambda: app.recording and app.current_run is not second)
                self.assertEqual(app.current_run.session_id, sid)
                self.assertEqual(system.call_count, 1)

                app._set_capture_source("内外同时")
                wait_for(lambda: app.recording and app.start_request is None and system.call_count == 2)
                self.assertEqual(app.capture_source, "system")
                self.assertEqual(app.source_control.get(), "系统声音")
                self.assertEqual(app.current_run.session_id, sid)
                self.assertIsNone(db.session(sid)[2])
                self.assertIn("已恢复原设置", app.status.get())

                app.orb.invoke()
                wait_for(lambda: not app.pending_runs)
                self.assertEqual(len(db.sessions()), 1)
                self.assertEqual([row[2:] for row in db.segments(sid)],
                                 [("第一段", ""), ("第二段", "Second segment")])
            finally:
                if app.recording:
                    app.toggle()
                app.close_overlay()
                for callback in app.tk.splitlist(app.tk.call("after", "info")):
                    app.after_cancel(callback)
                app.destroy()
