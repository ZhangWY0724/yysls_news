from __future__ import annotations

import base64
import json
import logging
from datetime import datetime
from typing import Any

import httpx

from app.config import config_store
from app.db import UserBinding, db

logger = logging.getLogger(__name__)

API_BASE = "https://s3.game.163.com/7540694694f2dddc"

HEADERS = {
    "Host": "s3.game.163.com",
    "Content-Type": "application/json",
    "Accept": "*/*",
    "Referer": "https://servicewechat.com/wx3f78b6f96e5992f4/445/page-frame.html",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/144.0.0.0 Safari/537.36 MicroMessenger/7.0.20.1781 "
        "MiniProgramEnv/Windows WindowsWechat/WMPF"
    ),
}


def decode_jwt_meta(token: str) -> dict[str, Any]:
    """解析 JWT payload 中的 authId、exp 等信息（不校验签名）"""
    out: dict[str, Any] = {"auth_id": "", "exp_ts": 0, "expires_at": ""}
    try:
        parts = token.strip().split(".")
        if len(parts) < 2:
            return out
        b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(b64).decode("utf-8", errors="ignore"))
        exp_ts = int(payload.get("exp") or 0)
        out["exp_ts"] = exp_ts
        if exp_ts > 0:
            out["expires_at"] = datetime.fromtimestamp(exp_ts).strftime("%Y-%m-%d %H:%M:%S")
        sub_raw = payload.get("sub")
        if isinstance(sub_raw, str) and sub_raw.startswith("{"):
            sub = json.loads(sub_raw)
            if sub.get("authId") is not None:
                out["auth_id"] = str(sub["authId"])
    except Exception:
        pass
    return out


class YyslsApiError(RuntimeError):
    pass


class YyslsApiClient:
    """封装燕云十六声小程序数据接口与 30 分钟本地缓存"""

    async def _get(self, path: str, token: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        q = {"access_token": token.strip()}
        if params:
            q.update(params)
        async with httpx.AsyncClient(timeout=18.0) as client:
            resp = await client.get(API_BASE + path, params=q, headers=HEADERS)
            if resp.status_code != 200:
                raise YyslsApiError(f"接口请求失败 (HTTP {resp.status_code})")
            body = resp.json()
        code = body.get("code")
        if not body.get("success") or code != 200:
            msg = body.get("msg") or f"接口返回异常 (code={code})"
            raise YyslsApiError(f"{msg}（若 Token 已失效请私聊重新 /绑定）")
        data = body.get("data")
        if not isinstance(data, dict):
            raise YyslsApiError("接口返回数据为空")
        return data

    async def verify_token_and_get_user(self, token: str) -> dict[str, Any]:
        return await self._get("/user/info", token)

    async def get_regional_data(
        self,
        binding: UserBinding,
        *,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], bool, float]:
        """返回 (data, from_cache, fetched_at_ts)"""
        ttl = max(60, int(config_store.load().cache_ttl_minutes) * 60)
        if not force_refresh:
            cached, ts = db.get_cache(binding.qq_id, "regional_data", ttl)
            if cached is not None:
                return cached, True, ts

        data = await self._get("/game/regional/data", binding.access_token, {"isInterior": "true"})
        ts = db.set_cache(binding.qq_id, "regional_data", data)

        # 顺手同步最新角色名与体力/心力快照到绑定表
        merge1 = data.get("merge1Vo") or {}
        db.update_binding_fields(
            binding.qq_id,
            role_id=str(data.get("roleId") or binding.role_id),
            role_name=str(data.get("roleName") or binding.role_name),
            role_avatar=str(data.get("roleAvatar") or binding.role_avatar),
            last_xinli=int(merge1.get("xinliVal") or 0),
            last_tili=int(merge1.get("tiliVal") or 0),
            last_sync_at=datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
        )
        return data, False, ts

    async def get_exploration_data(
        self,
        binding: UserBinding,
        *,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], bool, float]:
        ttl = max(60, int(config_store.load().cache_ttl_minutes) * 60)
        if not force_refresh:
            cached, ts = db.get_cache(binding.qq_id, "exploration_v2", ttl)
            if cached is not None:
                return cached, True, ts
        data = await self._get("/game/regional/explorationV2", binding.access_token)
        ts = db.set_cache(binding.qq_id, "exploration_v2", data)
        return data, False, ts

    async def get_goose_data(
        self,
        binding: UserBinding,
        *,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], bool, float]:
        ttl = max(60, int(config_store.load().cache_ttl_minutes) * 60)
        if not force_refresh:
            cached, ts = db.get_cache(binding.qq_id, "goose", ttl)
            if cached is not None:
                return cached, True, ts
        data = await self._get(
            "/game/regional/data/goose",
            binding.access_token,
            {"timeDate": "1", "isMine": "false"},
        )
        ts = db.set_cache(binding.qq_id, "goose", data)
        return data, False, ts


yysls_api = YyslsApiClient()
