"""Verified HTTPS through Windows WinHTTP when the bundled OpenSSL cannot start."""

from contextlib import ExitStack
import ctypes as ct
from ctypes import wintypes as wt

import httpx


class WinHttpClient:
    """Provide the synchronous POST interface used by the speech services."""

    def __init__(self, timeout):
        self.timeout = timeout
        self.session = None
        self.api = ct.WinDLL("winhttp", use_last_error=True)
        handle, text, number, pointer = wt.HANDLE, wt.LPCWSTR, wt.DWORD, ct.c_void_p
        signatures = {
            "WinHttpOpen": (handle, (text, number, text, text, number)),
            "WinHttpCloseHandle": (wt.BOOL, (handle,)),
            "WinHttpConnect": (handle, (handle, text, wt.WORD, number)),
            "WinHttpOpenRequest": (handle, (handle, text, text, text, text, pointer, number)),
            "WinHttpSetTimeouts": (wt.BOOL, (handle, ct.c_int, ct.c_int, ct.c_int, ct.c_int)),
            "WinHttpSetOption": (wt.BOOL, (handle, number, pointer, number)),
            "WinHttpSendRequest": (wt.BOOL, (handle, text, number, pointer, number, number, ct.c_size_t)),
            "WinHttpReceiveResponse": (wt.BOOL, (handle, pointer)),
            "WinHttpQueryHeaders": (wt.BOOL, (handle, number, text, pointer, ct.POINTER(number), ct.POINTER(number))),
            "WinHttpReadData": (wt.BOOL, (handle, pointer, number, ct.POINTER(number))),
        }
        for name, (result, arguments) in signatures.items():
            function = getattr(self.api, name)
            function.restype = result
            function.argtypes = arguments

    def __enter__(self):
        automatic_proxy = 4
        self.session = self._check(self.api.WinHttpOpen("TinglanNotes", automatic_proxy, None, None, 0))
        return self

    def __exit__(self, *_):
        if self.session:
            self.api.WinHttpCloseHandle(self.session)
            self.session = None

    @staticmethod
    def _check(result, request=None):
        if result:
            return result
        code = ct.get_last_error()
        if code == 12002:
            raise httpx.TimeoutException("Windows HTTPS 请求超时", request=request)
        if code == 12175:
            raise httpx.ConnectError("Windows HTTPS 证书校验失败", request=request)
        raise httpx.ConnectError(f"Windows HTTPS 错误 {code}", request=request)

    def post(self, url, *, headers=None, json=None, files=None, timeout=None):
        request = httpx.Request("POST", url, headers=headers, json=json, files=files)
        if request.url.scheme != "https":
            raise ValueError("只支持 HTTPS")
        body = request.read()
        header_lines = []
        for key, value in request.headers.multi_items():
            if "\r" in value or "\n" in value:
                raise ValueError("请求头包含换行")
            if key not in ("host", "content-length"):
                header_lines.append(f"{key}: {value}\r\n")
        header_text = "".join(header_lines)

        with ExitStack() as handles:
            connection = self._check(self.api.WinHttpConnect(
                self.session, request.url.host, request.url.port or 443, 0), request)
            handles.callback(self.api.WinHttpCloseHandle, connection)
            secure = 0x00800000
            handle = self._check(self.api.WinHttpOpenRequest(
                connection, "POST", request.url.raw_path.decode("ascii"), None, None, None, secure), request)
            handles.callback(self.api.WinHttpCloseHandle, handle)

            limits = timeout if timeout is not None else httpx.Timeout(self.timeout, connect=min(8., self.timeout))
            connect_ms = round(1000 * limits.connect)
            send_ms = round(1000 * limits.write)
            read_ms = round(1000 * limits.read)
            self._check(self.api.WinHttpSetTimeouts(handle, connect_ms, connect_ms, send_ms, read_ms), request)

            disable_feature, disable_redirects = 63, wt.DWORD(2)
            self._check(self.api.WinHttpSetOption(
                handle, disable_feature, ct.byref(disable_redirects), ct.sizeof(disable_redirects)), request)
            self._check(self.api.WinHttpSendRequest(
                handle, header_text, len(header_text), ct.c_char_p(body), len(body), len(body), 0), request)
            self._check(self.api.WinHttpReceiveResponse(handle, None), request)

            status, size = wt.DWORD(), wt.DWORD(ct.sizeof(wt.DWORD))
            query_numeric_status = 19 | 0x20000000
            self._check(self.api.WinHttpQueryHeaders(
                handle, query_numeric_status, None, ct.byref(status), ct.byref(size), None), request)
            buffer, count = ct.create_string_buffer(32768), wt.DWORD()
            response = bytearray()
            while True:
                self._check(self.api.WinHttpReadData(handle, buffer, len(buffer), ct.byref(count)), request)
                if not count.value:
                    break
                response.extend(buffer.raw[:count.value])
                if len(response) > 4 * 1024 * 1024:
                    raise httpx.ProtocolError("服务响应过长", request=request)
        return httpx.Response(status.value, content=bytes(response), request=request)
