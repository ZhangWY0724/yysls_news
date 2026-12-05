from __future__ import annotations

import asyncio
import base64
import gzip
import json
import socket
import ssl
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from cert_manager import ensure_host_certificate

TARGET_HOST = "s3.game.163.com"
TARGET_PATH_PREFIX = "/7540694694f2dddc/"
TARGET_APPID = "wx3f78b6f96e5992f4"


@dataclass
class CaptureResult:
    token: str
    url: str
    captured_at: str
    role_name: str = ""
    role_id: str = ""
    server_id: str = ""
    auth_id: str = ""
    expires_at: str = ""


def decode_jwt_info(token: str) -> tuple[str, str]:
    """解析 JWT payload 中的 authId 与过期时间 exp（仅解码，不校验签名）"""
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return "", ""
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8", errors="ignore"))
        exp_ts = int(payload.get("exp") or 0)
        exp_str = datetime.fromtimestamp(exp_ts).strftime("%Y-%m-%d %H:%M:%S") if exp_ts > 0 else ""

        auth_id = ""
        sub_raw = payload.get("sub")
        if isinstance(sub_raw, str) and sub_raw.startswith("{"):
            sub = json.loads(sub_raw)
            if sub.get("authId") is not None:
                auth_id = str(sub.get("authId"))
        return auth_id, exp_str
    except Exception:
        return "", ""


def _decode_http_body(body: bytes, content_encoding: str) -> bytes:
    enc = (content_encoding or "").lower()
    try:
        if "gzip" in enc:
            return gzip.decompress(body)
        if "deflate" in enc:
            try:
                return zlib.decompress(body)
            except Exception:
                return zlib.decompress(body, -zlib.MAX_WBITS)
    except Exception:
        pass
    return body


async def _read_http_message(
    reader: asyncio.StreamReader,
    is_response: bool = False,
) -> tuple[bytes, str, dict[str, str], bytes] | None:
    """读取一条完整的 HTTP/1.1 报文，返回 (raw_bytes, start_line, headers_lower, decoded_body)"""
    try:
        header_bytes = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, ConnectionError, OSError):
        return None

    header_text = header_bytes.decode("iso-8859-1")
    lines = header_text.split("\r\n")
    start_line = lines[0]
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    body_chunks: list[bytes] = []
    raw_body_chunks: list[bytes] = []

    te = headers.get("transfer-encoding", "").lower()
    if "chunked" in te:
        while True:
            size_line = await reader.readuntil(b"\r\n")
            raw_body_chunks.append(size_line)
            size_hex = size_line.split(b";", 1)[0].strip()
            chunk_size = int(size_hex, 16)
            if chunk_size == 0:
                trailer = await reader.readuntil(b"\r\n")
                raw_body_chunks.append(trailer)
                break
            chunk = await reader.readexactly(chunk_size)
            crlf = await reader.readexactly(2)
            body_chunks.append(chunk)
            raw_body_chunks.append(chunk + crlf)
    elif "content-length" in headers:
        length = max(0, int(headers["content-length"]))
        if length > 0:
            data = await reader.readexactly(length)
            body_chunks.append(data)
            raw_body_chunks.append(data)
    elif is_response:
        # 无 Content-Length 且非 chunked 且非 204/304 时，如果服务端标明 close 则读到 EOF
        parts = start_line.split(" ")
        status_code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 200
        if status_code not in (204, 304) and headers.get("connection", "").lower() == "close":
            rest = await reader.read()
            if rest:
                body_chunks.append(rest)
                raw_body_chunks.append(rest)

    raw_all = header_bytes + b"".join(raw_body_chunks)
    plain_body = _decode_http_body(b"".join(body_chunks), headers.get("content-encoding", ""))
    return raw_all, start_line, headers, plain_body


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


def find_free_port(start_port: int = 18888) -> int:
    for port in range(start_port, start_port + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("未能找到可用的本地监听端口")


class SelectiveMitmProxy:
    """
    轻量级选择性本地 HTTPS 代理：
    - 仅对 TARGET_HOST (s3.game.163.com) 执行本地动态证书解密以提取 access_token；
    - 其他所有域名均走透明 TCP 隧道透传，完全不解密、不影响日常上网与微信主链路。
    """

    def __init__(
        self,
        on_capture: Callable[[CaptureResult], None],
        on_log: Callable[[str], None],
        target_host: str = TARGET_HOST,
        target_path_prefix: str = TARGET_PATH_PREFIX,
        target_appid: str = TARGET_APPID,
    ) -> None:
        self.target_host = target_host.lower()
        self.target_path_prefix = target_path_prefix
        self.target_appid = target_appid
        self.on_capture = on_capture
        self.on_log = on_log

        self._server: asyncio.AbstractServer | None = None
        self._client_ssl_ctx: ssl.SSLContext | None = None
        self._upstream_ssl_ctx: ssl.SSLContext | None = None
        self.port: int = 18888

    def _init_ssl_contexts(self) -> None:
        cert_path, key_path = ensure_host_certificate(self.target_host)

        # 面向本机微信客户端的 TLS 上下文：仅宣告 http/1.1，避免 HTTP/2 帧复杂度
        c_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        c_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        try:
            c_ctx.set_alpn_protocols(["http/1.1"])
        except Exception:
            pass
        self._client_ssl_ctx = c_ctx

        # 面向真实上游服务器的 TLS 上下文
        u_ctx = ssl.create_default_context()
        try:
            u_ctx.set_alpn_protocols(["http/1.1"])
        except Exception:
            pass
        self._upstream_ssl_ctx = u_ctx

    async def start(self, preferred_port: int = 18888) -> int:
        self._init_ssl_contexts()
        self.port = find_free_port(preferred_port)
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", self.port)
        self.on_log(f"本地代理已启动：127.0.0.1:{self.port}（仅监听 {self.target_host}，其余流量透明透传）")
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            if hasattr(self._server, "abort_clients"):
                self._server.abort_clients()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=0.2)
            except Exception:
                pass
            self._server = None
            self.on_log("本地代理已停止")

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except Exception:
            writer.close()
            return

        first_line = head.split(b"\r\n", 1)[0].decode("iso-8859-1", errors="ignore")
        parts = first_line.split(" ")
        if len(parts) < 3:
            writer.close()
            return

        method, target, _ = parts[0].upper(), parts[1], parts[2]
        if method == "CONNECT":
            await self._handle_connect(target, reader, writer)
        else:
            await self._handle_plain_http(head, target, reader, writer)

    async def _handle_plain_http(
        self,
        first_head: bytes,
        target: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """普通明文 HTTP 请求透明转发"""
        parsed = urlparse(target)
        host = parsed.hostname or ""
        port = parsed.port or 80
        if not host:
            writer.close()
            return
        try:
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=15)
        except Exception:
            writer.close()
            return

        up_w.write(first_head)
        await up_w.drain()
        await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))

    async def _handle_connect(
        self,
        target: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if ":" in target:
            host, port_s = target.rsplit(":", 1)
            port = int(port_s) if port_s.isdigit() else 443
        else:
            host, port = target, 443

        host_l = host.lower().strip("[]")

        # 非目标域名：原生透明 TCP 透传，完全不解密！
        if host_l != self.target_host:
            try:
                up_r, up_w = await asyncio.wait_for(asyncio.open_connection(host_l, port), timeout=15)
            except Exception:
                try:
                    writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                    await writer.drain()
                except Exception:
                    pass
                writer.close()
                return

            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))
            return

        # 目标域名：建立本地 TLS 代理并转发到真实上游
        self.on_log(f"检测到目标域名连接：{host_l}:{port}")
        try:
            up_r, up_w = await asyncio.wait_for(
                asyncio.open_connection(host_l, port, ssl=self._upstream_ssl_ctx, server_hostname=host_l),
                timeout=15,
            )
        except Exception as exc:
            self.on_log(f"连接上游 {host_l} 失败：{exc}")
            try:
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                await writer.drain()
            except Exception:
                pass
            writer.close()
            return

        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()

        try:
            await writer.start_tls(self._client_ssl_ctx)  # type: ignore[arg-type]
        except Exception as exc:
            self.on_log(f"本地 TLS 握手失败（请确认已安装根证书）：{exc}")
            up_w.close()
            writer.close()
            return

        try:
            while True:
                req = await _read_http_message(reader, is_response=False)
                if req is None:
                    break
                raw_req, req_line, req_headers, _ = req

                # 转发请求给真实上游
                up_w.write(raw_req)
                await up_w.drain()

                # 读取上游响应并原样回传给微信客户端
                resp = await _read_http_message(up_r, is_response=True)
                if resp is None:
                    break
                raw_resp, _, resp_headers, resp_body = resp
                writer.write(raw_resp)
                await writer.drain()

                # 检查是否命中目标接口并提取 access_token
                self._inspect_exchange(host_l, req_line, req_headers, resp_body)

                if (
                    req_headers.get("connection", "").lower() == "close"
                    or resp_headers.get("connection", "").lower() == "close"
                ):
                    break
        except Exception as exc:
            self.on_log(f"目标连接转发结束：{exc}")
        finally:
            for w in (up_w, writer):
                try:
                    w.close()
                except Exception:
                    pass

    def _inspect_exchange(
        self,
        host: str,
        req_line: str,
        req_headers: dict[str, str],
        resp_body: bytes,
    ) -> None:
        parts = req_line.split(" ")
        if len(parts) < 2:
            return
        req_target = parts[1]
        parsed = urlparse(req_target)
        path = parsed.path or ""
        qs = parse_qs(parsed.query)
        token_list = qs.get("access_token") or []
        if not token_list:
            return

        referer = req_headers.get("referer", "")
        is_target_req = (
            self.target_path_prefix in path
            or (self.target_appid and self.target_appid in referer)
            or "/user/info" in path
        )
        if not is_target_req:
            return

        token = token_list[0].strip()
        if not token:
            return

        role_name = ""
        role_id = ""
        server_id = ""
        auth_id, expires_at = decode_jwt_info(token)

        # 若命中 /user/info 等含角色信息的接口，顺便解析角色名方便核对
        try:
            body_json: dict[str, Any] = json.loads(resp_body.decode("utf-8", errors="ignore"))
            data = body_json.get("data") or {}
            if isinstance(data, dict):
                if data.get("authId") is not None:
                    auth_id = str(data.get("authId"))
                role = data.get("roleInfoVo") or {}
                if isinstance(role, dict):
                    role_name = str(role.get("roleName") or "")
                    role_id = str(role.get("roleId") or "")
                    server_id = str(role.get("serverId") or "")
        except Exception:
            pass

        result = CaptureResult(
            token=token,
            url=f"https://{host}{path}",
            captured_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            role_name=role_name,
            role_id=role_id,
            server_id=server_id,
            auth_id=auth_id,
            expires_at=expires_at,
        )
        info_desc = f"角色：{role_name}" if role_name else f"AuthID：{auth_id or '未知'}"
        self.on_log(f"命中接口 {path} -> 已提取 access_token（{info_desc}，到期：{expires_at or '未知'}）")
        self.on_capture(result)
