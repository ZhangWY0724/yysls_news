from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import httpx
import websockets
from PIL import Image

from app.config import SnowLumaConfig, SnowLumaTarget, storage
from app.dynamic_parser import ParsedDynamic

logger = logging.getLogger(__name__)


class SnowLumaService:
    """
    B站动态监控的 SnowLuma (OneBot v11) 推送服务：
    - 支持正向 WebSocket（主动连接 SnowLuma）与反向 WebSocket（/onebot/ws）
    - 支持优先直走 Universal WS 发送（带 echo 回包校验），WS 未连时自动回退 HTTP API
    - 连接后自动调用 get_group_list 拉取全部 QQ 群聊供 WebUI 勾选
    - 内置多目标发信间隔保护，降低个人号风控风险
    """

    def __init__(self) -> None:
        self._log_cb: Callable[[str, str], None] | None = None
        self._ws_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

        self._active_ws: Any = None
        self._ws_kind: str = ""  # "forward_ws" | "reverse_ws"
        self._connected: bool = False
        self._connecting: bool = False
        self._self_id: int = 0
        self._last_error: str = ""

        self._pending_echos: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._echo_seq: int = 0
        self._groups: list[dict[str, Any]] = []
        self._groups_updated_at: str = ""

        self._send_lock = asyncio.Lock()
        self._last_send_ts: float = 0.0

    def set_logger(self, cb: Callable[[str, str], None]) -> None:
        self._log_cb = cb

    def _log(self, level: str, msg: str) -> None:
        if self._log_cb is not None:
            self._log_cb(level, msg)
        elif level == "ERROR":
            logger.error(msg)
        elif level == "WARN":
            logger.warning(msg)
        else:
            logger.info(msg)

    def get_status(self) -> dict[str, Any]:
        return {
            "connected": self._connected,
            "connecting": self._connecting,
            "running": self._ws_task is not None and not self._ws_task.done(),
            "ws_kind": self._ws_kind,
            "self_id": self._self_id,
            "last_error": self._last_error,
            "group_count": len(self._groups),
            "groups_updated_at": self._groups_updated_at,
        }

    def get_cached_groups(self) -> tuple[list[dict[str, Any]], str]:
        return list(self._groups), self._groups_updated_at

    async def connect(self) -> dict[str, Any]:
        await self.disconnect()
        cfg = storage.load_config().snowluma
        if cfg.mode == "reverse_ws":
            self._last_error = ""
            self._log("INFO", "[SnowLuma] 已切换为反向 WS 模式，等待 SnowLuma 连接 /onebot/ws")
            return self.get_status()

        if not (cfg.ws_url or "").strip():
            raise ValueError("请先填写 SnowLuma 正向 WebSocket 地址（如 ws://127.0.0.1:3001）")

        self._stop_event.clear()
        self._connecting = True
        self._ws_task = asyncio.create_task(self._forward_ws_loop(), name="bili-snowluma-ws")
        # 等待最多 2.5 秒让首次握手结果反馈到前端
        for _ in range(25):
            if self._connected or self._last_error:
                break
            await asyncio.sleep(0.1)
        return self.get_status()

    async def disconnect(self) -> None:
        self._stop_event.set()
        if self._ws_task is not None and not self._ws_task.done():
            self._ws_task.cancel()
            try:
                await asyncio.wait_for(self._ws_task, timeout=3)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        self._ws_task = None
        if self._ws_kind == "forward_ws":
            self._active_ws = None
            self._connected = False
            self._ws_kind = ""
        self._connecting = False
        for fut in list(self._pending_echos.values()):
            if not fut.done():
                fut.cancel()
        self._pending_echos.clear()

    async def _forward_ws_loop(self) -> None:
        backoff = 2
        while not self._stop_event.is_set():
            cfg = storage.load_config().snowluma
            if cfg.mode != "forward_ws":
                self._connecting = False
                return
            url = (cfg.ws_url or "").strip()
            if not url:
                self._last_error = "正向 WebSocket 地址为空"
                self._connecting = False
                return

            headers = {}
            if cfg.access_token.strip():
                headers["Authorization"] = f"Bearer {cfg.access_token.strip()}"

            try:
                self._connecting = True
                self._log("INFO", f"[SnowLuma] 正在连接正向 WS: {url}")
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
                    self._connecting = False
                    self._last_error = ""
                    backoff = 2
                    self._log("INFO", "[SnowLuma] 正向 WebSocket 已连接就绪")
                    asyncio.create_task(self._auto_fetch_groups())

                    async for raw in ws:
                        if self._stop_event.is_set():
                            break
                        await self._on_raw_message(raw)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = f"连接断开: {exc}"
                self._log("WARN", f"[SnowLuma] {self._last_error}，{backoff} 秒后重试")
            finally:
                self._connecting = False
                if self._ws_kind == "forward_ws":
                    self._active_ws = None
                    self._connected = False

            if not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    backoff = min(30, backoff * 2)

    async def handle_reverse_ws(self, fastapi_ws: Any) -> None:
        cfg = storage.load_config().snowluma
        if cfg.access_token.strip():
            auth = fastapi_ws.headers.get("authorization", "")
            token_q = fastapi_ws.query_params.get("access_token", "")
            expected = cfg.access_token.strip()
            if auth != f"Bearer {expected}" and token_q != expected:
                await fastapi_ws.close(code=1008)
                self._log("WARN", "[SnowLuma] 拒绝了鉴权失败的反向 WS 连接")
                return

        await fastapi_ws.accept()
        self._active_ws = fastapi_ws
        self._ws_kind = "reverse_ws"
        self._connected = True
        self._connecting = False
        self._last_error = ""
        self._log("INFO", "[SnowLuma] 反向 WebSocket 已连接就绪")
        asyncio.create_task(self._auto_fetch_groups())
        try:
            while True:
                raw = await fastapi_ws.receive_text()
                await self._on_raw_message(raw)
        except Exception as exc:
            self._log("WARN", f"[SnowLuma] 反向 WebSocket 已断开: {exc}")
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

        echo_key = data.get("echo")
        if echo_key is not None and "status" in data:
            fut = self._pending_echos.pop(str(echo_key), None)
            if fut is not None and not fut.done():
                fut.set_result(data)

    async def request_action(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float = 25.0,
        cfg: SnowLumaConfig | None = None,
    ) -> dict[str, Any]:
        """调用 OneBot v11 动作并等待回包（优先走已连接的 Universal WS，未连时回退 HTTP API）"""
        sl_cfg = cfg or storage.load_config().snowluma
        req_params = params or {}

        if self._active_ws is not None:
            self._echo_seq += 1
            echo = f"bili_{int(time.time()*1000)}_{self._echo_seq}"
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            self._pending_echos[echo] = fut
            payload = json.dumps({"action": action, "params": req_params, "echo": echo})
            try:
                if self._ws_kind == "reverse_ws":
                    await self._active_ws.send_text(payload)
                else:
                    await self._active_ws.send(payload)
                return await asyncio.wait_for(fut, timeout=timeout)
            finally:
                self._pending_echos.pop(echo, None)

        http_url = (sl_cfg.http_url or "").strip().rstrip("/")
        if http_url:
            headers = {"Content-Type": "application/json"}
            if sl_cfg.access_token.strip():
                headers["Authorization"] = f"Bearer {sl_cfg.access_token.strip()}"
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(f"{http_url}/{action}", headers=headers, json=req_params)
                body = resp.json() if resp.content else {}
                if not (200 <= resp.status_code < 300):
                    return {"status": "failed", "retcode": resp.status_code, "message": str(body or resp.text)}
                return body

        raise RuntimeError("SnowLuma 尚未连接，且未配置备用 HTTP 地址")

    async def _auto_fetch_groups(self) -> None:
        try:
            await asyncio.sleep(1.0)
            if self._connected:
                await self.refresh_group_list()
        except Exception as exc:
            self._log("WARN", f"[SnowLuma] 自动获取群聊列表失败: {exc}")

    async def refresh_group_list(self) -> list[dict[str, Any]]:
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
        self._log("INFO", f"[SnowLuma] 已获取 QQ 群聊列表，共 {len(groups)} 个群")
        return groups

    async def _send_segments(
        self,
        target_type: str,
        target_id: int,
        segments: list[dict[str, Any]],
        cfg: SnowLumaConfig | None = None,
    ) -> tuple[bool, str]:
        sl_cfg = cfg or storage.load_config().snowluma
        async with self._send_lock:
            min_gap = max(0.5, float(sl_cfg.send_interval_sec or 2.0))
            wait_sec = min_gap - (time.time() - self._last_send_ts)
            if wait_sec > 0:
                await asyncio.sleep(wait_sec)

            action = "send_group_msg" if target_type == "group" else "send_private_msg"
            id_key = "group_id" if target_type == "group" else "user_id"
            try:
                resp = await self.request_action(
                    action,
                    {id_key: int(target_id), "message": segments},
                    timeout=30.0,
                    cfg=sl_cfg,
                )
                self._last_send_ts = time.time()
                ok = resp.get("status") in (None, "ok") and int(resp.get("retcode") or 0) == 0
                if ok:
                    return True, "发送成功"
                err = resp.get("message") or resp.get("wording") or f"retcode={resp.get('retcode')}"
                return False, f"发送失败: {err}"
            except Exception as exc:
                return False, f"发送异常: {exc}"

    async def send_test_message(
        self,
        target_type: str,
        target_id: int,
        text: str = "【B站动态监控】SnowLuma OneBot v11 测试推送成功！",
    ) -> tuple[bool, str]:
        segs = [{"type": "text", "data": {"text": text}}]
        return await self._send_segments(target_type, target_id, segs)

    async def send_dynamic_image(
        self,
        target: SnowLumaTarget,
        dyn: ParsedDynamic,
        image_path: Path,
        cfg: SnowLumaConfig | None = None,
    ) -> tuple[bool, str]:
        sl_cfg = cfg or storage.load_config().snowluma
        if not image_path.exists():
            return False, "动态拼图文件不存在"

        segs: list[dict[str, Any]] = []
        if sl_cfg.include_text:
            header = f"【{dyn.author_name}】发布新动态"
            if dyn.pub_time:
                header += f"（{dyn.pub_time}）"
            lines = [header]
            if dyn.title:
                lines.append(dyn.title.strip()[:80])
            elif dyn.plain_text:
                brief = dyn.plain_text.replace("\n", " ").strip()
                if brief:
                    lines.append(brief[:90] + ("..." if len(brief) > 90 else ""))
            if dyn.dynamic_url:
                lines.append(dyn.dynamic_url)
            segs.append({"type": "text", "data": {"text": "\n".join(lines) + "\n"}})

        raw_bytes = image_path.read_bytes()
        # 兜底压缩：兼容之前已生成的超大 PNG（> 15MB），防止触发 QQ Highway 30MB 上限 (error_code=921)
        max_upload_bytes = 15 * 1024 * 1024
        if len(raw_bytes) > max_upload_bytes:
            try:
                with Image.open(io.BytesIO(raw_bytes)) as im:
                    rgb = im.convert("RGB")
                    if rgb.height > 60000:
                        scale = 60000 / rgb.height
                        rgb = rgb.resize((max(1, int(rgb.width * scale)), 60000), Image.Resampling.LANCZOS)
                    for q in (88, 82, 75, 68):
                        buf = io.BytesIO()
                        rgb.save(buf, format="JPEG", quality=q, optimize=True)
                        cand = buf.getvalue()
                        if len(cand) <= max_upload_bytes or q == 68:
                            self._log(
                                "INFO",
                                f"[SnowLuma] 检测到超大图片 ({len(raw_bytes)/1048576:.2f}MB)，已自动压缩为 {len(cand)/1048576:.2f}MB 后发送",
                            )
                            raw_bytes = cand
                            break
            except Exception as exc:
                self._log("WARN", f"[SnowLuma] 超大图自动压缩失败，尝试原图发送: {exc}")

        b64 = base64.b64encode(raw_bytes).decode("ascii")
        segs.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        return await self._send_segments(target.target_type, target.target_id, segs, cfg=sl_cfg)


snowluma_service = SnowLumaService()
