"""Ordered speech translation routes for interactive microphone sessions."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes
from ctypes import wintypes
import os
import queue
import ssl
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import httpx
import webrtcvad

from interpreter import SAMPLE_RATE, wav_bytes

PROVIDERS = ("DeepSeek", "Kimi 订阅")
KEYS = {"DeepSeek": ("deepseek_key",), "Kimi 订阅": ("kimi_key",)}
PROMPT = ("Interpret the latest transcript from Chinese into English or English into Simplified Chinese. "
          "Previous turns are context only: maintain the same terminology and resolve references across "
          "segments. Translate only the latest turn. Preserve numbers, names, qualifications and negations. "
          "Do not summarize, repeat earlier material or invent missing words. Return only the translation.")
MINUTE_BYTES = 60 * SAMPLE_RATE * 2
WHISPER_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "whisper"


def priority_order(value):
    order = []
    for provider in [*value.split("|"), *PROVIDERS]:
        if provider in PROVIDERS and provider not in order:
            order.append(provider)
    return order


def simplified_chinese(text):
    if sys.platform != "win32" or not text:
        return text
    convert = ctypes.WinDLL("kernel32").LCMapStringEx
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPCWSTR, ctypes.c_int,
                        wintypes.LPWSTR, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPARAM]
    convert.restype = ctypes.c_int
    simplified = 0x02000000  # LCMAP_SIMPLIFIED_CHINESE
    size = convert("zh-CN", simplified, text, -1, None, 0, None, None, 0)
    if not size:
        return text
    buffer = ctypes.create_unicode_buffer(size)
    if convert("zh-CN", simplified, text, -1, buffer, size, None, None, 0):
        return buffer.value
    return text


def online_client(timeout=30.):
    limits = httpx.Timeout(timeout, connect=min(8., timeout))
    try:
        return httpx.Client(timeout=limits)
    except FileNotFoundError:
        # Honor explicit certificate overrides. Otherwise retry with Windows' trusted roots.
        if sys.platform != "win32" or os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
            raise
        return httpx.Client(timeout=limits, verify=ssl.create_default_context())


def deepseek_transcript(client, key, pcm, *, timeout=30.):
    response = client.post("https://api.deepseek.com/v1/tools/asr",
                           headers={"Authorization": "Bearer " + key},
                           files={"file": ("speech.wav", wav_bytes(pcm), "audio/wav")},
                           timeout=httpx.Timeout(timeout, connect=min(8., timeout)))
    response.raise_for_status()
    return simplified_chinese(response.json()["text"].strip())


def local_transcript(pcm):
    exe = WHISPER_DIR / "whisper-cli.exe"
    model = WHISPER_DIR / "ggml-base-q5_1.bin"
    if not exe.is_file() or not model.is_file():
        raise RuntimeError("缺少本地语音模型")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([str(exe.resolve()), "-m", str(model.resolve()), "-f", "-", "-l", "auto",
                        "-otxt", "-of", "segment", "-nt", "-np", "-t", "4"], input=wav_bytes(pcm),
                       cwd=tmp, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                       timeout=90, check=True)
        return simplified_chinese((Path(tmp) / "segment.txt").read_text(encoding="utf-8-sig").strip())


def translate_text(client, provider, key, source, previous=None):
    kimi = provider == "Kimi 订阅"
    url = ("https://api.kimi.com/coding/v1/chat/completions" if kimi else
           "https://api.deepseek.com/chat/completions")
    messages = [{"role": "system", "content": PROMPT}]
    if previous:
        messages.extend([{"role": "user", "content": previous[0][-900:]},
                         {"role": "assistant", "content": previous[1][-900:]}])
    messages.append({"role": "user", "content": source})
    body = {"model": "kimi-for-coding" if kimi else "deepseek-flash", "messages": messages}
    if not kimi:
        body["thinking"] = {"type": "disabled"}
    reply = client.post(url, headers={"Authorization": f"Bearer {key}",
                                     "User-Agent": "ZhEnLiveInterpreter/1.0"}, json=body)
    reply.raise_for_status()
    text = reply.json()["choices"][0]["message"]["content"].strip()
    if not text:
        raise ValueError("空译文")
    return simplified_chinese(text)


def service_failure(exc):
    if isinstance(exc, FileNotFoundError):
        for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
            path = os.environ.get(name)
            if path and not Path(path).exists():
                return f"{name} 指向的证书位置不存在"
        if exc.filename:
            return f"缺少文件 {Path(exc.filename).name}"
        return "本机证书或连接文件不可用"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        description = {401: "密钥无效", 402: "余额不足", 403: "权限不足",
                       404: "接口或模型不可用", 429: "请求受限"}.get(code)
        return f"HTTP {code}（{description}）" if description else f"HTTP {code}"
    if isinstance(exc, httpx.TimeoutException):
        return "连接超时"
    if isinstance(exc, httpx.ConnectError):
        return "无法连接服务，请检查网络或证书"
    return str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__


def check_service_connection(provider, key):
    if not key:
        return False, "请先填写密钥"
    try:
        with online_client(12.) as client:
            checks = [("翻译", lambda: translate_text(client, provider, key, "连接测试"))]
            if provider == "DeepSeek":
                checks.insert(0, ("语音识别", lambda: deepseek_transcript(client, key, bytes(SAMPLE_RATE * 2), timeout=12.)))
            results = []
            succeeded = True
            for name, check in checks:
                try:
                    check()
                except Exception as exc:
                    succeeded = False
                    results.append(f"{name}失败（{service_failure(exc)}）")
                else:
                    results.append(f"{name}连接成功")
            return succeeded, " · ".join(results)
    except Exception as exc:
        return False, f"无法初始化在线连接 · {service_failure(exc)}"


def translate_segment(client, pcm, routes, keys, notify, previous=None):
    recognizers = ["DeepSeek 语音识别" if name == "DeepSeek" else "本地转写" for name in routes]
    if "本地转写" not in recognizers:
        recognizers.append("本地转写")
    source = ""
    failures = []
    for recognizer in recognizers:
        try:
            if recognizer == "本地转写":
                source = local_transcript(pcm)
            else:
                source = deepseek_transcript(client, keys["deepseek_key"], pcm)
            if source.upper() == "[BLANK_AUDIO]":
                return "", ""
            if not source:
                raise ValueError("未识别到文字")
            break
        except Exception as exc:
            failures.append(f"{recognizer} {service_failure(exc)}")

    if not source:
        notify(("status", "本段转写失败 · " + "，".join(failures)))
        return "", ""

    notify(("source", source))
    for name in routes:
        try:
            target = translate_text(client, name, keys[KEYS[name][0]], source, previous)
        except Exception as exc:
            failures.append(f"{name} 翻译 {service_failure(exc)}")
            continue
        recognition = "本地转写 · " if recognizer == "本地转写" else ""
        notify(("status", f"正在收音 · {recognition}{name}"))
        return source, target

    notify(("status", "本段翻译失败 · 已保留原文 · " + "，".join(failures)))
    return source, ""


VAD_FRAME_BYTES = SAMPLE_RATE * 2 // 50  # WebRTC accepts 20 ms frames.
PAUSE_BYTES = SAMPLE_RATE * 2


def vad_frames(app):
    remainder = b""
    while not app.stop_event.is_set() or not app.audio.empty():
        try:
            data = remainder + app.audio.get(timeout=.1)
        except queue.Empty:
            continue
        complete = len(data) - len(data) % VAD_FRAME_BYTES
        for pos in range(0, complete, VAD_FRAME_BYTES):
            yield data[pos:pos + VAD_FRAME_BYTES]
        remainder = data[complete:]
    if remainder:
        yield remainder


def speech_batches(app):
    detector = webrtcvad.Vad(1)
    heard_voice = False
    audio = bytearray()
    offset = quiet_bytes = 0
    for frame in vad_frames(app):
        voiced = detector.is_speech(frame.ljust(VAD_FRAME_BYTES, b"\0"), SAMPLE_RATE) and any(frame)
        offset += len(frame)
        if not audio and not any(frame):
            continue  # Omit only digital silence between segments. Retain quiet or uncertain speech.
        heard_voice = heard_voice or voiced
        audio.extend(frame)
        quiet_bytes = 0 if voiced else quiet_bytes + len(frame)
        if (heard_voice and quiet_bytes >= PAUSE_BYTES) or len(audio) >= MINUTE_BYTES:
            yield bytes(audio), offset - len(audio)
            audio.clear()
            heard_voice = False
            quiet_bytes = 0
    if audio:
        yield bytes(audio), offset - len(audio)


def priority_loop(app):
    sid = app.session_id
    jobs = queue.SimpleQueue()

    def segment_audio():
        try:
            for batch in speech_batches(app):
                jobs.put(batch)
        except Exception as exc:
            app.events.put(("status", f"音频分段失败 · {type(exc).__name__}"))
        finally:
            jobs.put(None)

    # ASR, HTTP and provider retries never run on the capture or segmentation threads.
    producer = threading.Thread(target=segment_audio, daemon=True)
    producer.start()
    try:
        if app.previous_saved is not None:
            app.previous_saved.wait()
        with ExitStack() as resources:
            client = None
            if app.translation_enabled:
                try:
                    client = resources.enter_context(online_client())
                except (OSError, ValueError, httpx.HTTPError) as exc:
                    app.translation_enabled = False
                    app.events.put(("status", f"在线服务不可用 · 已切换到本地转写 · {service_failure(exc)}"))
            previous = app.history_store.last_translation(sid) if client is not None else None
            for pcm, offset in iter(jobs.get, None):
                start = app.capture_started + offset / (2 * SAMPLE_RATE)
                end = app.capture_started + (offset + len(pcm)) / (2 * SAMPLE_RATE)
                if client is not None:
                    app.events.put(("status", "正在识别和翻译本段…"))
                    source, target = translate_segment(client, pcm, app.active_routes, app.route_keys,
                                                       app.events.put, previous)
                else:
                    app.events.put(("status", "正在本地转写本段…"))
                    target = ""
                    try:
                        source = local_transcript(pcm)
                    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                        reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                        app.events.put(("status", f"本段转写失败 · {reason}"))
                        continue
                    if source.upper() == "[BLANK_AUDIO]":
                        continue
                    app.events.put(("status", "正在收音 · 本地转写"))
                if source or target:
                    app.events.put(("final_pair", start, end, source, target, sid))
                if source and target:
                    previous = (source, target)
    finally:
        app.stop_event.set()
        producer.join()
