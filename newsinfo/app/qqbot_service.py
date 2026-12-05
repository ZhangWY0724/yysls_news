from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import random
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import httpx
import websockets
from PIL import Image

from app.config import QQBotBinding, QQBotConfig, storage
from app.dynamic_parser import ParsedDynamic

Image.MAX_IMAGE_PIXELS = None
logger = logging.getLogger(__name__)

TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
PROD_API_BASE = "https://api.sgroup.qq.com"
SANDBOX_API_BASE = "https://sandbox.api.sgroup.qq.com"

# GROUP_AND_C2C_EVENT (1 << 25): 群聊 @机器人 消息 + 单聊 C2C 消息
INTENT_GROUP_AND_C2C = 1 << 25


def _prepare_image_base64(image_path: Path, max_bytes: int = int(2.8 * 1024 * 1024)) -> str:
    """读取图片并转为 Base64；若体积过大则循环压缩/等比缩放，严格控制在 2.8MB 内（Base64 < 3.8MB）"""
    raw = image_path.read_bytes()
    if len(raw) <= max_bytes:
        return base64.b64encode(raw).decode("ascii")

    with Image.open(io.BytesIO(raw)) as src:
        im = src.convert("RGB")
        # 极端超长图先限制最大高度，避免触发 JPEG 限制或过大体积
        if im.height > 30000:
            scale = 30000 / im.height
            im = im.resize((max(320, int(im.width * scale)), 30000), Image.Resampling.LANCZOS)

        data = b""
        for quality in (88, 80, 72, 62):
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return base64.b64encode(data).decode("ascii")

        # 仍超限时按比例循环缩放，确保最终字节数严格 <= max_bytes
        cur = im
        for _ in range(5):
            ratio = min(0.85, (max_bytes / max(1, len(data))) ** 0.5 * 0.92)
            new_w = max(280, int(cur.width * ratio))
            new_h = max(280, int(cur.height * ratio))
            cur = cur.resize((new_w, new_h), Image.Resampling.LANCZOS)
            for quality in (75, 65, 55):
                buf = io.BytesIO()
                cur.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
                data = buf.getvalue()
                if len(data) <= max_bytes:
                    return base64.b64encode(data).decode("ascii")

        return base64.b64encode(data).decode("ascii")


class QQBotService:
    """QQ 官方机器人 API v2 长连接服务：Token 维护、WS 监听、6 位验证码绑定、主动发图"""

    def __init__(self) -> None:
        self._access_token: str = ""
        self._token_expire_at: float = 0.0
        self._token_key: tuple[str, str] = ("", "")

        self._ws_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._connected: bool = False
        self._connecting: bool = False
        self._bot_name: str = ""
        self._bot_id: str = ""
        self._last_error: str = ""
        self._session_id: str = ""
        self._last_seq: int | None = None

        # 6 位绑定验证码状态
        self._bind_code: str = ""
        self._bind_expire_at: float = 0.0
        self._last_bound_info: dict[str, Any] | None = None

        self._log_cb: Callable[[str, str], None] | None = None

    def set_logger(self, cb: Callable[[str, str], None]) -> None:
        self._log_cb = cb

    def _log(self, level: str, msg: str) -> None:
        if self._log_cb:
            self._log_cb(level, f"[QQBot] {msg}")
        else:
            logger.info("[QQBot] %s", msg)

    @staticmethod
    def _api_base(cfg: QQBotConfig) -> str:
        return SANDBOX_API_BASE if cfg.sandbox else PROD_API_BASE

    def get_status(self) -> dict[str, Any]:
        now = time.time()
        bind_active = bool(self._bind_code and now < self._bind_expire_at)
        if not bind_active and self._bind_code:
            self._bind_code = ""
            self._bind_expire_at = 0.0
        return {
            "connected": self._connected,
            "connecting": self._connecting,
            "running": self.is_running,
            "bot_name": self._bot_name,
            "bot_id": self._bot_id,
            "last_error": self._last_error,
            "bind_code": self._bind_code if bind_active else "",
            "bind_expires_in": max(0, int(self._bind_expire_at - now)) if bind_active else 0,
            "last_bound": self._last_bound_info,
        }

    @property
    def is_running(self) -> bool:
        return self._ws_task is not None and not self._ws_task.done()

    def generate_bind_code(self, ttl_seconds: int = 300) -> dict[str, Any]:
        code = f"{random.randint(0, 999999):06d}"
        self._bind_code = code
        self._bind_expire_at = time.time() + ttl_seconds
        self._last_bound_info = None
        self._log("INFO", f"已生成 6 位绑定验证码: {code}（有效期 {ttl_seconds} 秒）")
        return {
            "code": code,
            "expires_in": ttl_seconds,
        }

    def clear_bind_code(self) -> None:
        self._bind_code = ""
        self._bind_expire_at = 0.0

    async def get_access_token(self, cfg: QQBotConfig | None = None, force: bool = False) -> str:
        cfg = cfg or storage.load_config().qqbot
        app_id = (cfg.app_id or "").strip()
        secret = (cfg.client_secret or "").strip()
        if not app_id or not secret:
            raise ValueError("请先填写 QQ 机器人的 AppID 和 AppSecret")

        now = time.time()
        if (
            not force
            and self._access_token
            and self._token_key == (app_id, secret)
            and now < self._token_expire_at - 90
        ):
            return self._access_token

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                TOKEN_URL,
                json={"appId": app_id, "clientSecret": secret},
            )
            body = resp.json()
            if resp.status_code != 200 or not body.get("access_token"):
                msg = body.get("message") or body.get("msg") or resp.text[:200]
                raise RuntimeError(f"获取 QQBot access_token 失败: {msg}")

        token = str(body["access_token"])
        expires_in = int(body.get("expires_in") or 7200)
        self._access_token = token
        self._token_expire_at = now + expires_in
        self._token_key = (app_id, secret)
        return token

    async def _auth_headers(self, cfg: QQBotConfig) -> dict[str, str]:
        token = await self.get_access_token(cfg)
        return {
            "Authorization": f"QQBot {token}",
            "Content-Type": "application/json",
        }

    async def _get_gateway_url(self, cfg: QQBotConfig) -> str:
        headers = await self._auth_headers(cfg)
        url = f"{self._api_base(cfg)}/gateway"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers=headers)
            body = resp.json()
            if resp.status_code != 200 or not body.get("url"):
                msg = body.get("message") or resp.text[:200]
                raise RuntimeError(f"获取 QQBot Gateway 失败: {msg}")
            return str(body["url"])

    async def connect(self) -> dict[str, Any]:
        cfg = storage.load_config().qqbot
        # 先同步校验凭证与网关是否可用，立即给前端清晰反馈
        await self.get_access_token(cfg, force=True)
        await self._get_gateway_url(cfg)

        await self.disconnect()
        self._stop_event.clear()
        self._last_error = ""
        self._connecting = True
        self._ws_task = asyncio.create_task(self._ws_loop(), name="qqbot-ws-client")
        self._log("INFO", "正在建立 QQBot WebSocket 长连接...")

        # 最多等待 4 秒让 READY 握手完成
        for _ in range(20):
            if self._connected or self._last_error:
                break
            await asyncio.sleep(0.2)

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
        self._connected = False
        self._connecting = False
        self._session_id = ""
        self._last_seq = None

    async def _ws_loop(self) -> None:
        backoff = 2
        while not self._stop_event.is_set():
            cfg = storage.load_config().qqbot
            if not cfg.app_id.strip() or not cfg.client_secret.strip():
                self._last_error = "AppID 或 AppSecret 未配置"
                self._connecting = False
                self._connected = False
                return

            heartbeat_task: asyncio.Task[None] | None = None
            try:
                self._connecting = True
                token = await self.get_access_token(cfg)
                gw_url = await self._get_gateway_url(cfg)

                async with websockets.connect(gw_url, ping_interval=None, close_timeout=5) as ws:
                    backoff = 2
                    async for raw_msg in ws:
                        if self._stop_event.is_set():
                            break
                        payload = json.loads(raw_msg)
                        op = payload.get("op")
                        s = payload.get("s")
                        if s is not None:
                            self._last_seq = s

                        if op == 10:
                            # Hello -> 启动心跳并发送 Identify
                            interval_ms = int((payload.get("d") or {}).get("heartbeat_interval") or 30000)
                            if heartbeat_task:
                                heartbeat_task.cancel()
                            heartbeat_task = asyncio.create_task(
                                self._heartbeat_loop(ws, max(5.0, interval_ms / 1000.0))
                            )
                            identify = {
                                "op": 2,
                                "d": {
                                    "token": f"QQBot {token}",
                                    "intents": INTENT_GROUP_AND_C2C,
                                    "shard": [0, 1],
                                },
                            }
                            await ws.send(json.dumps(identify))

                        elif op == 0:
                            event_type = str(payload.get("t") or "")
                            data = payload.get("d") or {}
                            await self._handle_dispatch(event_type, data)

                        elif op == 7:
                            # Reconnect
                            self._log("INFO", "收到 QQ 网关重连指令，准备重新连接")
                            break

                        elif op == 9:
                            # Invalid Session
                            self._last_error = "QQBot 会话鉴权被拒绝，请检查 AppID/AppSecret 或事件权限"
                            self._log("ERROR", self._last_error)
                            break

                        elif op == 11:
                            # Heartbeat ACK
                            pass

            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = f"长连接异常: {exc}"
                self._log("WARN", f"{self._last_error}，{backoff} 秒后重试")
            finally:
                if heartbeat_task:
                    heartbeat_task.cancel()
                self._connected = False
                self._connecting = False

            if not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    backoff = min(30, backoff * 2)

    async def _heartbeat_loop(self, ws: Any, interval_sec: float) -> None:
        try:
            while not self._stop_event.is_set():
                await asyncio.sleep(interval_sec)
                await ws.send(json.dumps({"op": 1, "d": self._last_seq}))
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def _handle_dispatch(self, event_type: str, data: dict[str, Any]) -> None:
        if event_type == "READY":
            self._connected = True
            self._connecting = False
            self._last_error = ""
            self._session_id = str(data.get("session_id") or "")
            u = data.get("user") or {}
            self._bot_name = str(u.get("username") or "QQ机器人")
            self._bot_id = str(u.get("id") or "")
            self._log("INFO", f"长连接已就绪：{self._bot_name} (ID: {self._bot_id})")
            return

        if event_type == "GROUP_AT_MESSAGE_CREATE":
            content = str(data.get("content") or "").strip()
            group_openid = str(data.get("group_openid") or "").strip()
            msg_id = str(data.get("id") or "")
            if group_openid:
                await self._try_bind_from_message("group", group_openid, content, msg_id)

        elif event_type == "C2C_MESSAGE_CREATE":
            content = str(data.get("content") or "").strip()
            author = data.get("author") or {}
            user_openid = str(author.get("user_openid") or author.get("id") or "").strip()
            msg_id = str(data.get("id") or "")
            if user_openid:
                await self._try_bind_from_message("c2c", user_openid, content, msg_id)

    async def _try_bind_from_message(
        self,
        target_type: str,
        openid: str,
        content: str,
        msg_id: str,
    ) -> None:
        now = time.time()
        if not self._bind_code or now >= self._bind_expire_at:
            return

        # 去掉群聊 @ 带来的前后空格与斜杠，检查是否包含当前 6 位验证码
        cleaned = content.strip()
        if self._bind_code not in cleaned:
            return

        binding_id = f"{target_type}:{openid}"
        cfg = storage.load_config()
        existing = next((b for b in cfg.qqbot.bindings if b.id == binding_id), None)
        label_prefix = "QQ群聊" if target_type == "group" else "QQ私聊"
        short_id = openid[:6] + "..." + openid[-4:] if len(openid) > 12 else openid

        if existing is None:
            new_binding = QQBotBinding(
                id=binding_id,
                target_type="group" if target_type == "group" else "c2c",
                openid=openid,
                name=f"{label_prefix} ({short_id})",
                enabled=True,
                bound_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            cfg.qqbot.bindings.append(new_binding)
            storage.save_config(cfg)
            bound_obj = new_binding
            reply_text = f"绑定成功！当前{label_prefix}已接入 B站动态监控推送（可在 WebUI 修改备注名）。"
        else:
            existing.enabled = True
            storage.save_config(cfg)
            bound_obj = existing
            reply_text = f"当前{label_prefix}已在绑定列表中，已确保开启推送。"

        self._last_bound_info = bound_obj.model_dump()
        self.clear_bind_code()
        self._log("INFO", f"验证码匹配成功，已绑定 {bound_obj.name} ({binding_id})")

        try:
            await self.send_text_message(
                target_type=bound_obj.target_type,
                openid=bound_obj.openid,
                content=reply_text,
                msg_id=msg_id,
            )
        except Exception as exc:
            self._log("WARN", f"绑定成功但被动回复确认消息失败: {exc}")

    async def send_text_message(
        self,
        target_type: str,
        openid: str,
        content: str,
        msg_id: str = "",
        cfg: QQBotConfig | None = None,
    ) -> tuple[bool, str]:
        cfg = cfg or storage.load_config().qqbot
        headers = await self._auth_headers(cfg)
        base = self._api_base(cfg)
        path = f"/v2/groups/{openid}/messages" if target_type == "group" else f"/v2/users/{openid}/messages"
        payload: dict[str, Any] = {
            "content": content,
            "msg_type": 0,
        }
        if msg_id:
            payload["msg_id"] = msg_id
            payload["msg_seq"] = random.randint(1, 999999)

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(base + path, headers=headers, json=payload)
            if 200 <= resp.status_code < 300:
                return True, "发送成功"
            return False, f"HTTP {resp.status_code}: {resp.text[:200]}"

    async def send_dynamic_image(
        self,
        binding: QQBotBinding,
        dyn: ParsedDynamic,
        image_path: Path,
        cfg: QQBotConfig | None = None,
    ) -> tuple[bool, str]:
        """两步法向已绑定的 QQ 群聊或单聊主动推送动态拼图"""
        cfg = cfg or storage.load_config().qqbot
        if not image_path.exists():
            return False, f"图片文件不存在: {image_path.name}"

        try:
            headers = await self._auth_headers(cfg)
            base = self._api_base(cfg)
            is_group = binding.target_type == "group"
            files_path = f"/v2/groups/{binding.openid}/files" if is_group else f"/v2/users/{binding.openid}/files"
            msg_path = f"/v2/groups/{binding.openid}/messages" if is_group else f"/v2/users/{binding.openid}/messages"

            b64_data = _prepare_image_base64(image_path)

            async with httpx.AsyncClient(timeout=30.0) as client:
                # 第一步：上传图片获取 file_info
                up_resp = await client.post(
                    base + files_path,
                    headers=headers,
                    json={
                        "file_type": 1,
                        "file_data": b64_data,
                        "srv_send_msg": False,
                    },
                )
                up_body = up_resp.json() if up_resp.content else {}
                file_info = up_body.get("file_info")
                if not (200 <= up_resp.status_code < 300) or not file_info:
                    err = up_body.get("message") or up_resp.text[:200]
                    return False, f"上传图片失败 (HTTP {up_resp.status_code}): {err}"

                # 第二步：主动发送富媒体消息 (msg_type = 7)
                caption = f"【B站动态】{dyn.author_name}"
                if dyn.pub_time:
                    caption += f" ({dyn.pub_time})"

                send_resp = await client.post(
                    base + msg_path,
                    headers=headers,
                    json={
                        "content": caption,
                        "msg_type": 7,
                        "media": {"file_info": file_info},
                    },
                )
                if 200 <= send_resp.status_code < 300:
                    return True, "推送成功"
                err_body = send_resp.text[:200]
                return False, f"发送消息失败 (HTTP {send_resp.status_code}): {err_body}"
        except Exception as exc:
            logger.warning("QQBot 推送异常 (%s): %s", binding.name, exc)
            return False, f"推送异常: {exc}"


qqbot_service = QQBotService()
