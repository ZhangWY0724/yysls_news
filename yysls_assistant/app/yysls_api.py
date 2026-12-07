from __future__ import annotations

import asyncio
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

    async def _get(self, path: str, token: str, params: dict[str, Any] | None = None) -> Any:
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
        if not isinstance(data, (dict, list)):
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

    async def get_zhige_data(
        self,
        binding: UserBinding,
        *,
        game_mode: int = 1001,
        dimension: str = "10",
        max_record_pages: int = 30,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], bool, float]:
        """拉取止戈论剑全套数据（赛季 + 总览 + 趋势 + 全赛季最多300场战绩明细），带本地缓存与并发限流"""
        ttl = max(60, int(config_store.load().cache_ttl_minutes) * 60)
        cache_key = f"zhige_{game_mode}_{dimension}"
        if not force_refresh:
            cached, ts = db.get_cache(binding.qq_id, cache_key, ttl)
            if cached is not None:
                return cached, True, ts

        seasons_raw = await self._get("/game/zhige/seasons", binding.access_token)
        seasons = seasons_raw if isinstance(seasons_raw, list) else []
        cur_season = next((s for s in seasons if isinstance(s, dict) and s.get("isCurrent")), None)
        if cur_season is None and seasons and isinstance(seasons[0], dict):
            cur_season = seasons[0]
        season_id = int((cur_season or {}).get("seasonId") or 16)

        base_params = {"seasonId": str(season_id), "gameMode": str(game_mode)}
        ov_task = self._get("/game/zhige/overview", binding.access_token, base_params)
        tr_task = self._get(
            "/game/zhige/trend",
            binding.access_token,
            {**base_params, "dimension": str(dimension)},
        )
        rec1_task = self._get(
            "/game/zhige/records",
            binding.access_token,
            {**base_params, "pageNum": "1", "pageSize": "10"},
        )
        overview, trend, rec1 = await asyncio.gather(ov_task, tr_task, rec1_task)

        records_all: list[dict[str, Any]] = []
        total_rec = 0
        if isinstance(rec1, dict):
            total_rec = int(rec1.get("total") or 0)
            r1 = rec1.get("records") or []
            if isinstance(r1, list):
                records_all.extend(r1)

        # 5 并发翻页拉取全赛季战绩（上限 30 页 = 300 场，约 2~3 秒完成并缓存 30 分钟）
        pages_needed = min(max_record_pages, (total_rec + 9) // 10) if total_rec > 10 else 1
        if pages_needed > 1:
            sem = asyncio.Semaphore(5)

            async def _fetch_page(pg: int) -> Any:
                async with sem:
                    return await self._get(
                        "/game/zhige/records",
                        binding.access_token,
                        {**base_params, "pageNum": str(pg), "pageSize": "10"},
                    )

            extra_results = await asyncio.gather(
                *(_fetch_page(pg) for pg in range(2, pages_needed + 1)),
                return_exceptions=True,
            )
            for er in extra_results:
                if isinstance(er, dict) and isinstance(er.get("records"), list):
                    records_all.extend(er["records"])

        bundle = {
            "season": cur_season or {"seasonId": season_id, "name": "当前赛季"},
            "overview": overview if isinstance(overview, dict) else {},
            "trend": trend if isinstance(trend, dict) else {},
            "records": records_all,
            "total_records": total_rec,
            "game_mode": game_mode,
        }
        ts = db.set_cache(binding.qq_id, cache_key, bundle)
        return bundle, False, ts

    async def get_zhige_summary_data(
        self,
        binding: UserBinding,
        *,
        dimension: str = "10",
        max_record_pages: int = 30,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], bool, float]:
        """并发拉取止戈 5 大模式总览，并自动选中场次最多的主力模式拉取全赛季趋势与战绩"""
        ttl = max(60, int(config_store.load().cache_ttl_minutes) * 60)
        cache_key = f"zhige_summary_{dimension}"
        if not force_refresh:
            cached, ts = db.get_cache(binding.qq_id, cache_key, ttl)
            if cached is not None:
                return cached, True, ts

        seasons_raw = await self._get("/game/zhige/seasons", binding.access_token)
        seasons = seasons_raw if isinstance(seasons_raw, list) else []
        cur_season = next((s for s in seasons if isinstance(s, dict) and s.get("isCurrent")), None)
        if cur_season is None and seasons and isinstance(seasons[0], dict):
            cur_season = seasons[0]
        season_id = int((cur_season or {}).get("seasonId") or 16)

        mode_ids = (1001, 1002, 1005, 1003, 1004)
        ov_results = await asyncio.gather(
            *(
                self._get(
                    "/game/zhige/overview",
                    binding.access_token,
                    {"seasonId": str(season_id), "gameMode": str(mid)},
                )
                for mid in mode_ids
            ),
            return_exceptions=True,
        )
        all_overviews: dict[int, dict[str, Any]] = {}
        for mid, res in zip(mode_ids, ov_results):
            all_overviews[mid] = res if isinstance(res, dict) else {}

        # 自动挑选场次最多的主力模式（全部为 0 时默认 1001 论剑）
        primary_mode = max(mode_ids, key=lambda m: int(all_overviews[m].get("gameCount") or 0))
        if int(all_overviews[primary_mode].get("gameCount") or 0) <= 0:
            primary_mode = 1001

        primary_ov = all_overviews[primary_mode]
        base_params = {"seasonId": str(season_id), "gameMode": str(primary_mode)}
        trend: dict[str, Any] = {}
        records_all: list[dict[str, Any]] = []
        total_rec = 0

        if primary_ov.get("hasData") or int(primary_ov.get("gameCount") or 0) > 0:
            tr_task = self._get(
                "/game/zhige/trend",
                binding.access_token,
                {**base_params, "dimension": str(dimension)},
            )
            rec1_task = self._get(
                "/game/zhige/records",
                binding.access_token,
                {**base_params, "pageNum": "1", "pageSize": "10"},
            )
            tr_res, rec1_res = await asyncio.gather(tr_task, rec1_task, return_exceptions=True)
            if isinstance(tr_res, dict):
                trend = tr_res
            if isinstance(rec1_res, dict):
                total_rec = int(rec1_res.get("total") or 0)
                r1 = rec1_res.get("records") or []
                if isinstance(r1, list):
                    records_all.extend(r1)

            pages_needed = min(max_record_pages, (total_rec + 9) // 10) if total_rec > 10 else 1
            if pages_needed > 1:
                sem = asyncio.Semaphore(5)

                async def _fetch_page(pg: int) -> Any:
                    async with sem:
                        return await self._get(
                            "/game/zhige/records",
                            binding.access_token,
                            {**base_params, "pageNum": str(pg), "pageSize": "10"},
                        )

                extra_results = await asyncio.gather(
                    *(_fetch_page(pg) for pg in range(2, pages_needed + 1)),
                    return_exceptions=True,
                )
                for er in extra_results:
                    if isinstance(er, dict) and isinstance(er.get("records"), list):
                        records_all.extend(er["records"])

        bundle = {
            "season": cur_season or {"seasonId": season_id, "name": "当前赛季"},
            "all_overviews": all_overviews,
            "primary_mode": primary_mode,
            "overview": primary_ov,
            "trend": trend,
            "records": records_all,
            "total_records": total_rec,
        }
        ts = db.set_cache(binding.qq_id, cache_key, bundle)
        return bundle, False, ts


yysls_api = YyslsApiClient()
