import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import numpy as np

from interpreter import FRAME_SAMPLES, SAMPLE_RATE
from routes import (MINUTE_BYTES, check_service_connection, priority_loop, simplified_chinese,
                    speech_batches, translate_segment, translate_text)


def buffered_app(pcm):
    app = SimpleNamespace(audio=queue.SimpleQueue(), events=queue.SimpleQueue(), stop_event=threading.Event(),
                          session_id=7, translation_enabled=True, capture_started=100., route_keys={}, active_routes=["DeepSeek"],
                          history_store=Mock(), previous_saved=None)
    for pos in range(0, len(pcm), FRAME_SAMPLES * 2):
        app.audio.put(pcm[pos:pos + FRAME_SAMPLES * 2])
    app.stop_event.set()
    return app


class SpeechBatchTests(unittest.TestCase):
    def setUp(self):
        # Deterministic labels isolate the cut timing from VAD's acoustic model.
        vad = patch("routes.webrtcvad.Vad")
        vad.start().return_value.is_speech.side_effect = lambda frame, rate: any(frame)
        self.addCleanup(vad.stop)

    def test_quiet_speech_short_pauses_and_exact_tail(self):
        # Quiet speech below the old gate and a mid-sentence pause must all survive.
        samples = np.full(125 * SAMPLE_RATE + 17, 150, dtype="<i2")
        samples[15*SAMPLE_RATE:15*SAMPLE_RATE + SAMPLE_RATE//2] = 0
        pcm = samples.tobytes()
        batches = list(speech_batches(buffered_app(pcm)))
        self.assertEqual([p for _, p in batches], [0, MINUTE_BYTES, 2 * MINUTE_BYTES])
        self.assertEqual(b"".join(data for data, _ in batches), pcm)

    def test_pause_at_59_seconds_keeps_every_sample_once(self):
        samples = np.full(61 * SAMPLE_RATE, 1500, dtype="<i2")
        samples[58*SAMPLE_RATE:59*SAMPLE_RATE] = 0
        pcm = samples.tobytes()
        batches = list(speech_batches(buffered_app(pcm)))
        self.assertEqual([offset for _, offset in batches], [0, 59 * SAMPLE_RATE * 2])
        self.assertEqual(b"".join(data for data, _ in batches), pcm)

    def test_pause_submits_while_mic_is_open(self):
        pcm = b"\x10\x01" * (2*SAMPLE_RATE) + bytes(2*SAMPLE_RATE)
        app = buffered_app(pcm)
        app.stop_event.clear()
        batches = speech_batches(app)
        self.assertEqual(next(batches), (pcm, 0))
        app.stop_event.set()
        self.assertEqual(list(batches), [])

    def test_long_silence_and_trailing_speech(self):
        speech = b"\x12\x01" * SAMPLE_RATE
        gap = bytes(8 * SAMPLE_RATE)
        batches = list(speech_batches(buffered_app(speech + gap + speech)))
        self.assertEqual(len(batches), 2)
        self.assertEqual(batches[0], (speech + bytes(2*SAMPLE_RATE), 0))
        tail, start = batches[-1]
        self.assertTrue(tail.endswith(speech))
        self.assertEqual(start + len(tail), 2*len(speech) + len(gap))

    def test_context_and_timestamps_while_audio_arrives_during_translation(self):
        first = b"\x11\x01" * (60 * SAMPLE_RATE)
        app = buffered_app(first)
        app.stop_event.clear()
        app.history_store.last_translation.return_value = ("上一次", "Earlier")
        contexts = []
        def translate(client, pcm, routes, keys, notify, previous):
            contexts.append(previous)
            if len(contexts) == 1:
                app.audio.put(b"\x20\x01" * (3 * SAMPLE_RATE))
                app.stop_event.set()
                return "胰岛素", "insulin"
            return "它", "it"
        with patch("routes.translate_segment", side_effect=translate):
            priority_loop(app)
        self.assertEqual(contexts, [("上一次", "Earlier"), ("胰岛素", "insulin")])
        pairs = []
        while not app.events.empty():
            event = app.events.get()
            if event[0] == "final_pair":
                pairs.append(event)
        self.assertEqual([(e[1],e[2],e[5]) for e in pairs], [(100.,160.,7),(160.,163.,7)])

    def test_transcription_only_saves_source_without_translation(self):
        app = buffered_app(b"\x11\x01" * SAMPLE_RATE)
        app.translation_enabled = False
        with patch("routes.local_transcript", return_value="中文讲座笔记") as recognition, \
             patch("routes.translate_segment") as translation:
            priority_loop(app)
        recognition.assert_called_once()
        translation.assert_not_called()
        events = list(iter(lambda: app.events.get_nowait() if not app.events.empty() else None, None))
        self.assertIn(("final_pair", 100., 101., "中文讲座笔记", "", 7), events)

    def test_missing_http_client_file_does_not_stop_local_transcription(self):
        app = buffered_app(b"\x11\x01" * SAMPLE_RATE)
        with patch("routes.httpx.Client", side_effect=FileNotFoundError("missing certificate")), \
             patch("routes.local_transcript", return_value="仍能记下原文") as local:
            priority_loop(app)
        local.assert_called_once()
        self.assertFalse(app.translation_enabled)
        events = list(iter(lambda: app.events.get_nowait() if not app.events.empty() else None, None))
        self.assertIn(("final_pair", 100., 101., "仍能记下原文", "", 7), events)

    def test_local_only_does_not_initialize_http_client(self):
        app = buffered_app(b"\x11\x01" * SAMPLE_RATE)
        app.translation_enabled = False
        with patch("routes.httpx.Client") as client, patch("routes.local_transcript", return_value="离线笔记"):
            priority_loop(app)
        client.assert_not_called()

    def test_empty_exact_minute_and_digital_silence(self):
        self.assertEqual(list(speech_batches(buffered_app(b""))), [])
        with patch("routes.translate_segment") as translate:
            priority_loop(buffered_app(bytes(MINUTE_BYTES)))
            translate.assert_not_called()

    def test_online_recognition_failure_keeps_a_local_transcript(self):
        notifications = []
        paths = []

        def reply(request):
            paths.append(request.url.path)
            return httpx.Response(503)

        with httpx.Client(transport=httpx.MockTransport(reply)) as client, \
             patch("routes.local_transcript", return_value="保留下来的原文") as local:
            pair = translate_segment(client, b"\0" * 640, ["DeepSeek"], {"deepseek_key": "test"},
                                     notifications.append)
        local.assert_called_once()
        self.assertEqual(paths, ["/v1/tools/asr", "/chat/completions"])
        self.assertEqual(pair, ("保留下来的原文", ""))
        self.assertIn(("source", "保留下来的原文"), notifications)
        self.assertIn("已保留原文", notifications[-1][1])

    def test_connection_probes_distinguish_speech_and_translation(self):
        paths = []

        def reply(request):
            paths.append(request.url.path)
            if request.url.path == "/v1/tools/asr":
                self.assertIn(b"RIFF", request.content)
                return httpx.Response(200, json={"text": ""})
            return httpx.Response(401)

        with patch("routes.online_client", return_value=httpx.Client(transport=httpx.MockTransport(reply))):
            success, message = check_service_connection("DeepSeek", "test")
        self.assertFalse(success)
        self.assertEqual(paths, ["/v1/tools/asr", "/chat/completions"])
        self.assertIn("语音识别连接成功", message)
        self.assertIn("密钥无效", message)

    def test_windows_transcript_converts_traditional_chinese_to_simplified(self):
        import sys
        if sys.platform != "win32":
            self.skipTest("Windows text mapping")
        self.assertEqual(simplified_chinese("麥克風錄製繁體，會議筆記。 English"),
                         "麦克风录制繁体，会议笔记。 English")

    def test_latest_turn_and_context_are_separate(self):
        captured = {}
        def reply(request):
            import json
            captured.update(json.loads(request.content))
            return httpx.Response(200, json={"choices":[{"message":{"content":"它结合受体。"}}]})
        with httpx.Client(transport=httpx.MockTransport(reply)) as client:
            translate_text(client,"Kimi 订阅","fixture","It binds the receptor.",("Insulin","胰岛素"))
        self.assertEqual([m["content"] for m in captured["messages"][1:]],
                         ["Insulin","胰岛素","It binds the receptor."])


class MixedAudioTests(unittest.TestCase):
    def test_mixes_inputs_without_waiting_for_silent_stream_and_keeps_tail(self):
        from system_audio import PcmMixer

        packets = []
        mixer = PcmMixer(lambda data, frames, timing, status: packets.append(data))
        mic = (26000).to_bytes(2, "little", signed=True)
        system = (12000).to_bytes(2, "little", signed=True)
        clipped = (32767).to_bytes(2, "little", signed=True)
        block = mixer.BLOCK

        mixer.add("mic", block, mic * block, "")
        mixer.add("system", block, system * block, "")
        for end in range(block * 2, mixer.BUFFER + block * 2, block):
            mixer.add("mic", end, mic * block, "")
        self.assertEqual(b"".join(packets), clipped * block)
        mixer.add("mic", end + 11, mic * 11, "")
        mixer.finish()
        self.assertEqual(b"".join(packets), clipped * block + mic * (end + 11 - block))
