from __future__ import annotations

import base64
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from app.config import WebhookConfig
from app.dynamic_parser import ParsedDynamic

logger = logging.getLogger(__name__)


def build_webhook_payload(dyn: ParsedDynamic, image_path: Path, include_base64: bool = True) -> dict[str, Any]:
    """构造通用 Webhook JSON 负载，方便对接任意下游服务或机器人"""
    payload: dict[str, Any] = {
        "event": "bilibili.dynamic.new",
        "sent_at": datetime.now().isoformat(timespec="seconds"),
        "dynamic": {
            "id": dyn.dynamic_id,
            "type": dyn.dynamic_type,
            "url": dyn.dynamic_url,
            "pub_time": dyn.pub_time,
            "pub_action": dyn.pub_action,
            "title": dyn.title,
            "text": dyn.plain_text,
        },
        "author": {
            "uid": dyn.uid,
            "name": dyn.author_name,
            "face": dyn.author_face,
        },
        "image_filename": image_path.name,
        "image_path": str(image_path),
    }
    if include_base64 and image_path.exists():
        raw = image_path.read_bytes()
        payload["image_base64"] = base64.b64encode(raw).decode("ascii")
        payload["image_mime"] = "image/png"
    return payload


async def send_webhook(
    config: WebhookConfig,
    dyn: ParsedDynamic,
    image_path: Path,
    force: bool = False,
) -> tuple[bool, str]:
    """
    发送动态拼图到 Webhook：
    - mode == 'json': POST application/json，包含 dynamic/author 元数据与 image_base64
    - mode == 'multipart': POST multipart/form-data，包含 image 文件字段与 payload JSON 字段
    """
    if not force and not config.enabled:
        return False, "Webhook 未启用（已仅本地生成图片）"
    url = (config.url or "").strip()
    if not url:
        return False, "Webhook URL 为空"
    if not image_path.exists():
        return False, f"图片文件不存在: {image_path}"

    headers = dict(config.headers or {})
    timeout = max(3, int(config.timeout or 15))

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            if config.mode == "multipart":
                payload = build_webhook_payload(dyn, image_path, include_base64=False)
                img_bytes = image_path.read_bytes()
                files = {
                    "image": (image_path.name, img_bytes, "image/png"),
                }
                data = {
                    "payload": json.dumps(payload, ensure_ascii=False),
                }
                resp = await client.post(url, headers=headers, data=data, files=files)
            else:
                payload = build_webhook_payload(dyn, image_path, include_base64=True)
                resp = await client.post(url, headers=headers, json=payload)

        if 200 <= resp.status_code < 300:
            return True, f"推送成功 (HTTP {resp.status_code})"
        snippet = resp.text[:200].strip()
        return False, f"推送失败 (HTTP {resp.status_code}): {snippet}"
    except Exception as exc:
        logger.warning("Webhook 推送异常: %s", exc)
        return False, f"推送异常: {exc}"
