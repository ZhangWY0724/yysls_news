from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
import websockets

from app.config import config_store

logger = logging.getLogger(__name__)

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]


class OneBotClient:
    """
    对接 SnowLuma（OneBot v11 协议）：
    - 支持正向 WebSocket（主动连接 SnowLuma WS）与反向 WebSocket（/onebot/ws）
    - 支持通过当前 WS 连接或 OneBot HTTP API 发送文本与 Base64 图片
    - 内置异步限流发送队列（防个人号高频发消息风控）
    """

    def __init__(self) -> None:
        self._logs: deque[dict[str, str]] = deque(maxlen=150)
        self._event_handler: EventHandler | None = None

        self._ws_task: asyncio.Task[None] | None = None
        self._sender_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

        self._active_ws: Any = None
        self._ws_kind: str = ""  # "forward_ws" | "reverse_ws"
        self._connected: bool = False
        self._self_id: int = 0
        self._last_error: str = ""
        self._last_event_at: str = ""

        self._send_queue: asyncio.Queue[tuple[str, dict[str, Any], asyncio.Future[dict[str, Any]] | None]] = (
            asyncio.Queue()
        )
        self._last_send_ts: float = 0.0
        self._pending_echos: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._echo_seq: int = 0
        self._groups: list[dict[str, Any]] = []
        self._groups_updated_at: str = ""

    def log(self, level: str, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._logs.appendleft({"time": ts, "level": level, "message": msg})
        if level == "ERROR":
            logger.error(msg)
        elif level == "WARN":
            logger.warning(msg)
        else:
            logger.info(msg)

    def get_logs(self) -> list[dict[str, str]]:
        return list(self._logs)

    def set_event_handler(self, handler: EventHandler) -> None:
        self._event_handler = handler

    def get_status(self) -> dict[str, Any]:
        return {
            "connected": self._connected,
            "ws_kind": self._ws_kind,
            "self_id": self._self_id,
            "last_error": self._last_error,
            "last_event_at": self._last_event_at,
            "queue_size": self._send_queue.qsize(),
            "group_count": len(self._groups),
            "groups_updated_at": self._groups_updated_at,
        }

    def get_cached_groups(self) -> tuple[list[dict[str, Any]], str]:
        return list(self._groups), self._groups_updated_at

    def start(self) -> None:
        self._stop_event.clear()
        if self._sender_task is None or self._sender_task.done():
            self._sender_task = asyncio.create_task(self._sender_loop(), name="onebot-send-queue")

        cfg = config_store.load().onebot
        if cfg.enabled and cfg.mode == "forward_ws":
            if self._ws_task is None or self._ws_task.done():
                self._ws_task = asyncio.create_task(self._forward_ws_loop(), name="onebot-forward-ws")

    async def stop(self) -> None:
        self._stop_event.set()
        for task in (self._ws_task, self._sender_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(task, timeout=3)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
        self._ws_task = None
        self._sender_task = None
        self._active_ws = None
        self._connected = False

    async def restart(self) -> None:
        await self.stop()
        self.start()

    async def _forward_ws_loop(self) -> None:
        backoff = 2
        while not self._stop_event.is_set():
            cfg = config_store.load().onebot
            if not cfg.enabled or cfg.mode != "forward_ws":
                self._connected = False
                return
            url = (cfg.ws_url or "").strip()
            if not url:
                self._last_error = "OneBot 正向 WebSocket 地址为空"
                await asyncio.sleep(5)
                continue

            headers = {}
            if cfg.access_token.strip():
                headers["Authorization"] = f"Bearer {cfg.access_token.strip()}"

            try:
                self.log("INFO", f"[OneBot] 正在连接 SnowLuma 正向 WS: {url}")
                async with websockets.connect(
                    url,
                    additional_headers=headers or None,
                    ping_interval=25,
                    ping_timeout=15,
                    max_size=16 * 1024 * 1024,
                ) as ws:
                    self._active_ws = ws
                    self._ws_kind = "forward_ws"
                    self._connected = True
                    self._last_error = ""
                    backoff = 2
                    self.log("INFO", "[OneBot] 正向 WebSocket 已连接就绪")
                    asyncio.create_task(self._auto_fetch_groups())

                    async for raw in ws:
                        if self._stop_event.is_set():
                            break
                        await self._on_raw_message(raw)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = f"正向 WS 断开: {exc}"
                self.log("WARN", f"[OneBot] {self._last_error}，{backoff} 秒后重试")
            finally:
                if self._ws_kind == "forward_ws":
                    self._active_ws = None
                    self._connected = False

            if not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    backoff = min(30, backoff * 2)

    async def handle_reverse_ws(self, fastapi_ws: Any) -> None:
        """供 FastAPI /onebot/ws 端点托管 SnowLuma 反向 WebSocket 连接"""
        cfg = config_store.load().onebot
        if cfg.access_token.strip():
            auth = fastapi_ws.headers.get("authorization", "")
            token_q = fastapi_ws.query_params.get("access_token", "")
            expected = cfg.access_token.strip()
            if auth != f"Bearer {expected}" and token_q != expected:
                await fastapi_ws.close(code=1008)
                self.log("WARN", "[OneBot] 拒绝了鉴权失败的反向 WS 连接")
                return

        await fastapi_ws.accept()
        self._active_ws = fastapi_ws
        self._ws_kind = "reverse_ws"
        self._connected = True
        self._last_error = ""
        self.log("INFO", "[OneBot] SnowLuma 反向 WebSocket 已连接")
        asyncio.create_task(self._auto_fetch_groups())
        try:
            while True:
                raw = await fastapi_ws.receive_text()
                await self._on_raw_message(raw)
        except Exception as exc:
            self.log("WARN", f"[OneBot] 反向 WebSocket 已断开: {exc}")
        finally:
            if self._active_ws is fastapi_ws:
                self._active_ws = None
                self._connected = False
                self._ws_kind = ""

    async def _on_raw_message(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except Exception:
            return
        if not isinstance(data, dict):
            return

        if data.get("self_id"):
            self._self_id = int(data["self_id"])

        # 处理 WS 发信或查询的 echo 回包
        echo_key = data.get("echo")
        if echo_key is not None and "status" in data:
            fut = self._pending_echos.pop(str(echo_key), None)
            if fut is not None and not fut.done():
                fut.set_result(data)
                return
            if data.get("status") != "ok" or int(data.get("retcode") or 0) != 0:
                self.log(
                    "WARN",
                    f"[OneBot] WS 调用返回失败: retcode={data.get('retcode')} msg={data.get('message') or data.get('wording') or data}",
                )
            return

        post_type = data.get("post_type")
        if post_type:
            self._last_event_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if post_type in ("message", "message_sent") and self._event_handler is not None:
            asyncio.create_task(self._safe_dispatch(data))

    async def _safe_dispatch(self, event: dict[str, Any]) -> None:
        try:
            if self._event_handler is not None:
                await self._event_handler(event)
        except Exception as exc:
            self.log("ERROR", f"[指令处理异常] {exc}")

    async def _sender_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                action, params, fut = await self._send_queue.get()
            except asyncio.CancelledError:
                break

            cfg = config_store.load().onebot
            min_gap = max(0.5, float(cfg.send_interval_sec or 2.0))
            wait_sec = min_gap - (time.time() - self._last_send_ts)
            if wait_sec > 0:
                await asyncio.sleep(wait_sec)

            try:
                res = await self._execute_action(action, params)
                self._last_send_ts = time.time()
                if not res.get("ok"):
                    self.log("WARN", f"[OneBot] 调用 {action} 未成功: {res}")
                if fut and not fut.done():
                    fut.set_result(res)
            except Exception as exc:
                self.log("WARN", f"[OneBot] 调用 {action} 失败: {exc}")
                if fut and not fut.done():
                    fut.set_result({"ok": False, "error": str(exc)})

    async def _send_via_ws(self, action: str, params: dict[str, Any], echo: str | None = None) -> dict[str, Any]:
        if echo is None:
            self._echo_seq += 1
            echo = f"act_{int(time.time()*1000)}_{self._echo_seq}"
        payload = json.dumps({"action": action, "params": params, "echo": echo})
        if self._ws_kind == "reverse_ws":
            await self._active_ws.send_text(payload)
        else:
            await self._active_ws.send(payload)
        return {"ok": True, "via": self._ws_kind, "echo": echo}

    async def request_action(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """发送需要同步回包的只读 OneBot API（如 get_group_list），优先走 WS echo 匹配"""
        req_params = params or {}
        if self._active_ws is not None:
            self._echo_seq += 1
            echo = f"req_{int(time.time()*1000)}_{self._echo_seq}"
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            self._pending_echos[echo] = fut
            try:
                await self._send_via_ws(action, req_params, echo=echo)
                return await asyncio.wait_for(fut, timeout=timeout)
            finally:
                self._pending_echos.pop(echo, None)

        cfg = config_store.load().onebot
        http_url = (cfg.http_url or "").strip().rstrip("/")
        if http_url:
            headers = {"Content-Type": "application/json"}
            if cfg.access_token.strip():
                headers["Authorization"] = f"Bearer {cfg.access_token.strip()}"
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(f"{http_url}/{action}", headers=headers, json=req_params)
                return resp.json() if resp.content else {}

        raise RuntimeError("SnowLuma 尚未连接，无法拉取群聊列表")

    async def _auto_fetch_groups(self) -> None:
        try:
            await asyncio.sleep(1.0)
            if self._connected:
                await self.refresh_group_list()
        except Exception as exc:
            self.log("WARN", f"[OneBot] 自动获取群聊列表失败: {exc}")

    async def refresh_group_list(self) -> list[dict[str, Any]]:
        """调用 OneBot v11 get_group_list 拉取当前机器人已加入的全部群聊"""
        resp = await self.request_action("get_group_list", {"no_cache": True}, timeout=12.0)
        if resp.get("status") not in (None, "ok") or int(resp.get("retcode") or 0) != 0:
            raise RuntimeError(f"get_group_list 失败: {resp.get('message') or resp.get('wording') or resp}")
        raw_list = resp.get("data")
        if not isinstance(raw_list, list):
            raw_list = []

        groups: list[dict[str, Any]] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            gid = int(item.get("group_id") or 0)
            if gid <= 0:
                continue
            groups.append(
                {
                    "group_id": gid,
                    "group_name": str(item.get("group_name") or f"群 {gid}"),
                    "member_count": int(item.get("member_count") or 0),
                    "max_member_count": int(item.get("max_member_count") or 0),
                }
            )
        groups.sort(key=lambda g: (-g["member_count"], g["group_id"]))
        self._groups = groups
        self._groups_updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.log("INFO", f"[OneBot] 已获取当前 QQ 群聊列表，共 {len(groups)} 个群")
        return groups

    async def _execute_action(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        cfg = config_store.load().onebot
        http_url = (cfg.http_url or "").strip().rstrip("/")

        # 优先走已连通的 Universal WebSocket（避免 HTTP 端口/Token 不一致导致静默 401）
        if self._active_ws is not None:
            try:
                return await self._send_via_ws(action, params)
            except Exception as ws_exc:
                self.log("WARN", f"[OneBot] WS 调用 {action} 失败，尝试回退 HTTP: {ws_exc}")

        if http_url:
            headers = {"Content-Type": "application/json"}
            if cfg.access_token.strip():
                headers["Authorization"] = f"Bearer {cfg.access_token.strip()}"
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(f"{http_url}/{action}", headers=headers, json=params)
                body = resp.json() if resp.content else {}
                ok = 200 <= resp.status_code < 300 and body.get("retcode", 0) == 0
                return {"ok": ok, "status_code": resp.status_code, "data": body}

        raise RuntimeError("WebSocket 未连接且未配置 OneBot HTTP 地址")

    async def call_action(self, action: str, params: dict[str, Any], wait: bool = False) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        fut = loop.create_future() if wait else None
        await self._send_queue.put((action, params, fut))
        if fut is not None:
            return await fut
        return {"ok": True, "queued": True}

    @staticmethod
    def build_segments(
        text: str = "",
        image_path: Path | None = None,
        at_qq: int | None = None,
        reply_to: int | str | None = None,
    ) -> list[dict[str, Any]]:
        segs: list[dict[str, Any]] = []
        if reply_to is not None and str(reply_to).strip():
            segs.append({"type": "reply", "data": {"id": str(reply_to).strip()}})
        if at_qq:
            segs.append({"type": "at", "data": {"qq": str(at_qq)}})
            segs.append({"type": "text", "data": {"text": " "}})
        if text:
            segs.append({"type": "text", "data": {"text": text}})
        if image_path is not None and image_path.exists():
            b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
            segs.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        return segs

    async def send_private(
        self,
        user_id: int,
        text: str = "",
        image_path: Path | None = None,
        reply_to: int | str | None = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        segs = self.build_segments(text=text, image_path=image_path, reply_to=reply_to)
        return await self.call_action("send_private_msg", {"user_id": int(user_id), "message": segs}, wait=wait)

    async def send_group(
        self,
        group_id: int,
        text: str = "",
        image_path: Path | None = None,
        at_qq: int | None = None,
        reply_to: int | str | None = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        segs = self.build_segments(text=text, image_path=image_path, at_qq=at_qq, reply_to=reply_to)
        return await self.call_action("send_group_msg", {"group_id": int(group_id), "message": segs}, wait=wait)


onebot_client = OneBotClient()
