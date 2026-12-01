"""Ordered speech translation routes for interactive microphone sessions."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes
from ctypes import wintypes
import os
import queue
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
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
ASR_CHUNK_BYTES = 8 * SAMPLE_RATE * 2
TRANSLATION_SPAN = 20.
TRANSLATION_IDLE = 10.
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
        try:
            context = ssl.create_default_context()
        except FileNotFoundError:
            if os.environ.get("HTTPS_PROXY") or os.environ.get("ALL_PROXY"):
                raise
            from windows_https import WinHttpClient

            return WinHttpClient(timeout)
        return httpx.Client(timeout=limits, verify=context)


def deepseek_transcript(client, key, pcm, *, timeout=30.):
    response = client.post("https://api.deepseek.com/v1/tools/asr",
                           headers={"Authorization": "Bearer " + key},
                           files={"file": ("speech.wav", wav_bytes(pcm), "audio/wav")},
                           timeout=httpx.Timeout(timeout, connect=min(8., timeout)))
    response.raise_for_status()
    return simplified_chinese(response.json()["text"].strip())


def local_transcript(pcm, language="auto"):
    exe = WHISPER_DIR / "whisper-cli.exe"
    model = WHISPER_DIR / "ggml-base-q5_1.bin"
    if not exe.is_file() or not model.is_file():
        raise RuntimeError("缺少本地语音模型")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([str(exe.resolve()), "-m", str(model.resolve()), "-f", "-", "-l", language, "-mc", "0", "-sns",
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
        message = str(exc)
        if message.startswith("Windows HTTPS "):
            return message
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


NON_SPEECH = re.compile(
    r"^(?:\[|\()\s*(?:music(?: playing)?|applause|silence|blank_audio|音乐|掌声|字幕(?:[:：].*)?)\s*(?:\]|\))$",
    re.IGNORECASE,
)


def recognize_segment(client, pcm, keys, notify, language):
    failures = []
    if client is not None and keys.get("deepseek_key"):
        try:
            source = deepseek_transcript(client, keys["deepseek_key"], pcm, timeout=12.)
            if source.upper() == "[BLANK_AUDIO]" or NON_SPEECH.fullmatch(source):
                return ""
            if source:
                notify(("status", "正在收音 · DeepSeek 识别"))
                return source
            failures.append("DeepSeek 未返回文字")
        except Exception as exc:
            failures.append(f"DeepSeek 语音识别 {service_failure(exc)}")

    try:
        source = local_transcript(pcm, language)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        failures.append(f"本地转写 {service_failure(exc)}")
        notify(("status", "本段转写失败 · " + "，".join(failures)))
        return ""
    notify(("status", "在线识别不可用 · 本段由本地转写" if failures else "正在收音 · 本地转写"))
    return "\n".join(line for line in source.splitlines() if not NON_SPEECH.fullmatch(line.strip()))


def transient_translation_failure(exc):
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return code in (408, 429) or 500 <= code < 600
    return False


def translate_paragraph(client, routes, keys, source, previous, notify):
    failures = {}
    retry = []
    for attempt in range(2):
        candidates, retry = (routes if attempt == 0 else retry), []
        for name in candidates:
            try:
                return translate_text(client, name, keys[KEYS[name][0]], source, previous)
            except Exception as exc:
                failures[name] = f"{name} {service_failure(exc)}"
                if transient_translation_failure(exc):
                    retry.append(name)
        if attempt == 0 and retry:
            time.sleep(1)
    notify(("translation_issue", "本段翻译失败 · 已保留原文，可在会话中补翻 · " + "，".join(failures.values())))
    return ""


SESSION_TRANSLATION_CHARS = 1500
SESSION_TRANSLATION_SECONDS = 60


def session_translation_batches(segments, missing_only, exclude=()):
    covered = set(exclude)
    if missing_only:
        covered_from = float("inf")
        for sid, _, _, _, target, first_id in reversed(segments):
            if target.strip():
                covered_from = min(covered_from, first_id)
            if sid >= covered_from:
                covered.add(sid)

    batch = []
    chars = 0
    for sid, start, end, source, _, _ in segments:
        source = source.strip()
        if not source and sid not in covered:
            continue
        if batch and (sid in covered or chars + 1 + len(source) > SESSION_TRANSLATION_CHARS
                      or end - batch[0][1] > SESSION_TRANSLATION_SECONDS):
            yield batch[0][0], batch[-1][0], "\n".join(row[2] for row in batch)
            batch = []
            chars = 0
        if sid not in covered:
            chars += len(source) + bool(batch)
            batch.append((sid, start, source))
    if batch:
        yield batch[0][0], batch[-1][0], "\n".join(row[2] for row in batch)


def session_translation_parts(source):
    while len(source) > SESSION_TRANSLATION_CHARS:
        head = source[:SESSION_TRANSLATION_CHARS]
        split = max((head.rfind(mark) + 1 for mark in ("。", "！", "？", ". ", "\n", " ")))
        if split < SESSION_TRANSLATION_CHARS // 2:
            split = SESSION_TRANSLATION_CHARS
        part, source = source[:split].strip(), source[split:].lstrip()
        if part:
            yield part
    if source:
        yield source


def translate_session(store, session_id, candidates, keys, missing_only, notify, cancelled, *,
                      through_id=None, awaiting_live=(), on_saved=None):
    rows = store.translation_segments(session_id, through_id=through_id)
    batches = list(session_translation_batches(rows, missing_only, awaiting_live))
    if not batches:
        return ("没有需要补翻的原文" if missing_only else "这个会话还没有原文"), False
    if not candidates:
        return "请先在设置里配置 DeepSeek 或 Kimi 翻译密钥", False
    translations = []
    previous = None
    total = len(batches)
    issues = []

    def report_issue(event):
        issues.append(event[1].rsplit(" · ", 1)[-1])

    with online_client() as client:
        for index, (first, last, source) in enumerate(batches, 1):
            targets = []
            for part in session_translation_parts(source):
                if cancelled.is_set():
                    return "", bool(translations) and missing_only
                notify(f"正在{'补翻' if missing_only else '翻译'} · {index}/{total} 段")
                target = translate_paragraph(client, candidates, keys, part, previous, report_issue)
                if not target:
                    progress = (f"已保存 {index - 1}/{total} 段" if missing_only else "已保留原有译文")
                    reason = f" · {issues[-1]}" if issues else ""
                    return f"会话翻译中断 · {progress}{reason}", bool(translations) and missing_only
                targets.append(target)
                previous = (part, target)
            translation = (first, last, "\n".join(targets))
            if missing_only:
                store.save_session_translations(session_id, [translation])
                if on_saved is not None:
                    on_saved(*translation)
            translations.append(translation)
    if not missing_only:
        if cancelled.is_set():
            return "", False
        store.save_session_translations(session_id, translations, replace=True)
    return f"{'补翻完成' if missing_only else '整场翻译完成'} · 已保存 {total} 段译文", True


def translate_batches(app, client, jobs):
    if app.previous_saved is not None:
        app.previous_saved.wait()
    previous = app.history_store.last_translation(app.session_id)
    pending = []

    def flush():
        nonlocal previous
        if not pending:
            return
        source = " ".join(chunk[2] for chunk in pending)
        last_start = pending[-1][0]
        target = translate_paragraph(client, app.active_routes, app.route_keys, source, previous, app.events.put)
        if target:
            app.events.put(("translation", last_start, source, target, pending[0][0], pending[-1][1]))
            previous = (source, target)
        else:
            app.events.put(("translation_skipped", pending[0][0], last_start))
        pending.clear()

    while True:
        try:
            job = jobs.get(timeout=TRANSLATION_IDLE) if pending else jobs.get()
        except queue.Empty:
            flush()
            continue
        if job is None:
            flush()
            return
        pending.append(job)
        if job[1] - pending[0][0] >= TRANSLATION_SPAN:
            flush()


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
        if (heard_voice and quiet_bytes >= PAUSE_BYTES) or len(audio) >= ASR_CHUNK_BYTES:
            if heard_voice:
                yield bytes(audio), offset - len(audio)
            audio.clear()
            heard_voice = False
            quiet_bytes = 0
    if heard_voice:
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

    producer = threading.Thread(target=segment_audio, daemon=True)
    producer.start()
    translations = queue.SimpleQueue()
    translator = None
    with ExitStack() as resources:
        try:
            client = None
            if app.translation_enabled or app.asr_key:
                try:
                    client = resources.enter_context(online_client())
                except (OSError, ValueError, httpx.HTTPError) as exc:
                    event = "translation_issue" if app.translation_enabled else "status"
                    app.translation_enabled = False
                    app.events.put((event, f"在线服务不可用 · {service_failure(exc)}"))
            if client is not None and app.translation_enabled:
                def translate():
                    try:
                        translate_batches(app, client, translations)
                    except Exception as exc:
                        app.events.put(("status", f"翻译中断 · 已保留原文 · {service_failure(exc)}"))
                translator = threading.Thread(target=translate, daemon=True)
                translator.start()
            if app.previous_recognized is not None:
                app.previous_recognized.wait()
            for pcm, offset in iter(jobs.get, None):
                start = app.capture_started + offset / (2 * SAMPLE_RATE)
                end = app.capture_started + (offset + len(pcm)) / (2 * SAMPLE_RATE)
                app.events.put(("status", "正在识别本段原文…"))
                source = recognize_segment(client, pcm, {"deepseek_key": app.asr_key}, app.events.put, app.language)
                if source:
                    app.events.put(("final_pair", start, end, source, "", sid, translator is not None))
                    if translator is not None:
                        translations.put((start, end, source))
        finally:
            app.stop_event.set()
            producer.join()
            app.recognized.set()
            if translator is not None:
                translations.put(None)
                translator.join()
