from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from pathlib import Path
from typing import Any

from app.db import db
from app.game_configs import REGION_SCORE_FIELDS, game_configs, resolve_liupai_label

logger = logging.getLogger(__name__)

# 支持的 5 大排行榜维度标识
RANK_DIMENSIONS: tuple[str, ...] = ("goose", "fashion", "explore", "graduation", "recharge")

RANK_META: dict[str, dict[str, Any]] = {
    "goose": {
        "title": "武林造诣榜",
        "short_title": "造诣榜",
        "subtitle": "全服绑定游侠武林造诣排行",
        "col_label": "武林造诣",
        "cmd_hint": "/造诣榜",
        "accent": (184, 130, 38),
        "bg_tint": (253, 247, 233),
        "source": "dashen",
    },
    "fashion": {
        "title": "绝世风华榜",
        "short_title": "风华榜",
        "subtitle": "全服绑定游侠外观风华排行",
        "col_label": "风华值",
        "cmd_hint": "/风华榜",
        "accent": (168, 86, 124),
        "bg_tint": (252, 242, 246),
        "source": "dashen",
    },
    "explore": {
        "title": "江湖探索榜",
        "short_title": "探索榜",
        "subtitle": "八大区域探索度总和排行",
        "col_label": "总探索度",
        "cmd_hint": "/探索榜",
        "accent": (46, 130, 118),
        "bg_tint": (236, 246, 244),
        "source": "dashen",
    },
    "graduation": {
        "title": "流派毕业榜",
        "short_title": "毕业榜",
        "subtitle": "120 阶实战毕业率排行",
        "col_label": "毕业率",
        "cmd_hint": "/毕业榜",
        "accent": (64, 108, 158),
        "bg_tint": (238, 244, 251),
        "source": "dashen",
    },
    "recharge": {
        "title": "江湖豪侠榜",
        "short_title": "累充榜",
        "subtitle": "江湖豪侠累计充值排行",
        "col_label": "累计充值",
        "cmd_hint": "/累充榜",
        "accent": (176, 82, 62),
        "bg_tint": (252, 241, 238),
        "source": "dashen",
    },
}

_GRAD_VER_CACHE: str = ""
_BACKFILL_LOCK = asyncio.Lock()


def get_grad_model_version_tag() -> str:
    """基于 graduation_models 目录模型文件信息生成版本指纹，模型更新后自动触发重算。"""
    global _GRAD_VER_CACHE
    models_dir = Path(__file__).resolve().parent / "graduation_models"
    parts: list[str] = []
    if models_dir.exists():
        for p in sorted(models_dir.glob("*.json.gz")):
            try:
                st = p.stat()
                parts.append(f"{p.name}:{st.st_size}:{int(st.st_mtime)}")
            except OSError:
                continue
    sig = hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()[:12]
    _GRAD_VER_CACHE = f"grad_{sig}"
    return _GRAD_VER_CACHE


def parse_recharge_amount(amount_text: str, raw_text: str = "") -> float | None:
    """从网易大神累计充值文本中解析金额（元）；解析失败返回 None。"""
    for txt in (amount_text, raw_text):
        if not txt:
            continue
        m = re.search(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*元", str(txt))
        if m:
            try:
                val = float(m.group(1).replace(",", ""))
                if val >= 0:
                    return val
            except ValueError:
                pass
    if amount_text:
        cleaned = re.sub(r"[^0-9.]", "", str(amount_text))
        if cleaned:
            try:
                val = float(cleaned)
                if val >= 0:
                    return val
            except ValueError:
                pass
    return None


def mask_recharge_amount(amount: float) -> str:
    """累充金额脱敏：仅保留整数部分第一位数字，其余位全部用 * 代替。"""
    if amount < 0:
        return "未同步"
    n = int(amount)
    s = str(max(0, n))
    if len(s) <= 1:
        return f"¥{s}"
    return f"¥{s[0]}{'*' * (len(s) - 1)}"


def sync_from_regional(
    qq_id: int,
    data: dict[str, Any],
    fetched_at: float,
    *,
    fallback_role_name: str = "",
    fallback_role_avatar: str = "",
) -> None:
    """将小程序 regional_data 沉淀到公共画像缓存（不触碰网易大神字段）。"""
    if not data:
        return
    try:
        cur_val = int(data.get("xiuWeiKungFu") or 0)
        max_val = int(data.get("maxXiuWeiKungFu") or 0)
        goose_raw = cur_val if cur_val > 0 else max_val

        fashion_score = int(data.get("fashionScore") or 0)
        fashion_info = game_configs.get_fashion_level(fashion_score)
        fashion_name = str(fashion_info.get("name") or "")

        explore_score = sum(int(data.get(skey) or 0) for skey, _ in REGION_SCORE_FIELDS)

        kf_main = game_configs.get_kongfu(data.get("kongfuMain"))
        kf_sub = game_configs.get_kongfu(data.get("kongfuSub"))
        main_lp = str(kf_main.get("liupai_name") or "")
        sub_lp = str(kf_sub.get("liupai_name") or "")
        liupai_label = resolve_liupai_label(main_lp, sub_lp)

        club_name = str(data.get("clubName") or "").strip()
        school_name = str(game_configs.get_school_info(data.get("school")).get("name") or "").strip()

        db.upsert_profile_mini(
            int(qq_id),
            role_id=str(data.get("roleId") or ""),
            role_name=str(data.get("roleName") or fallback_role_name or "无名游侠"),
            role_avatar=str(data.get("roleAvatar") or fallback_role_avatar or ""),
            school_name=school_name,
            club_name=club_name,
            liupai_label=liupai_label,
            icon1_url=str(kf_main.get("pic_url") or ""),
            icon2_url=str(kf_sub.get("pic_url") or ""),
            goose_raw=goose_raw,
            fashion_score=fashion_score,
            fashion_name=fashion_name,
            explore_score=explore_score,
            regional_updated_at=float(fetched_at),
        )
    except Exception as exc:
        logger.warning("同步小程序公共画像失败 (qq=%s): %s", qq_id, exc)


def sync_from_graduation(qq_id: int, report: Any, source_ts: float) -> None:
    """将毕业率与期望 DPS 计算结果沉淀到公共画像缓存。"""
    try:
        db.upsert_profile_graduation(
            int(qq_id),
            grad_pct=float(report.current_grad_pct),
            grad_adps=float(getattr(report, "current_adps", 0.0) or 0.0),
            grad_grade=str(report.grade_code or ""),
            grad_liupai=str(report.liupai_full_name or ""),
            grad_model_ver=get_grad_model_version_tag(),
            grad_source_ts=float(source_ts),
        )
    except Exception as exc:
        logger.warning("同步毕业率公共画像失败 (qq=%s): %s", qq_id, exc)


def sync_from_recharge(
    qq_id: int,
    data: dict[str, Any],
    fetched_at: float,
    *,
    fallback_role_id: str = "",
    fallback_role_name: str = "",
    fallback_role_avatar: str = "",
) -> None:
    """将网易大神累计充值结果沉淀到公共画像缓存（严格隔离，不触碰小程序字段）。"""
    if not data:
        return
    try:
        amount = parse_recharge_amount(
            str(data.get("amount_text") or ""),
            str(data.get("raw_text") or ""),
        )
        if amount is None:
            return
        db.upsert_profile_dashen_recharge(
            int(qq_id),
            ds_role_id=str(data.get("role_id") or fallback_role_id or ""),
            ds_role_name=str(data.get("role_name") or fallback_role_name or "无名游侠"),
            ds_role_avatar=str(data.get("role_avatar") or fallback_role_avatar or ""),
            recharge_amount=amount,
            recharge_updated_at=float(fetched_at),
        )
    except Exception as exc:
        logger.warning("同步网易大神累充公共画像失败 (qq=%s): %s", qq_id, exc)


def _backfill_sync_worker(*, compute_grad: bool = True) -> dict[str, int]:
    """同步回填网易大神全五榜存量缓存（ds_role_bundle 角色画像 + 毕业率 + ds_recharge 累充）。"""
    from app.graduation_engine import UnsupportedLiupaiError, evaluate_graduation

    grad_ver = get_grad_model_version_tag()
    existing_map = {int(r["qq_id"]): r for r in db.list_profile_caches()}
    stats = {"mini": 0, "grad": 0, "dashen": 0}

    # 1. 回填网易大神角色基础画像与毕业率（来自 dashen_bindings + role_cache.ds_role_bundle）
    for ds_b, payload, ts in db.list_latest_dashen_role_snapshots():
        if not payload:
            continue
        cur = existing_map.get(ds_b.qq_id)
        need_role = (
            cur is None
            or float(cur.get("regional_updated_at") or 0.0) < ts
            or not str(cur.get("role_name") or "")
        )
        if need_role:
            sync_from_regional(
                ds_b.qq_id,
                payload,
                ts,
                fallback_role_name=ds_b.role_name,
                fallback_role_avatar=ds_b.role_avatar,
            )
            stats["mini"] += 1

        if compute_grad:
            cur_g_ver = str((cur or {}).get("grad_model_ver") or "")
            cur_g_ts = float((cur or {}).get("grad_source_ts") or 0.0)
            cur_g_pct = float((cur or {}).get("grad_pct") if (cur or {}).get("grad_pct") is not None else -1.0)
            cur_g_adps = float((cur or {}).get("grad_adps") or 0.0)
            need_grad = cur_g_ver != grad_ver or cur_g_ts < ts or (cur_g_pct >= 0 and cur_g_adps <= 0)
            if need_grad:
                try:
                    report = evaluate_graduation(payload)
                    sync_from_graduation(ds_b.qq_id, report, ts)
                    stats["grad"] += 1
                except UnsupportedLiupaiError:
                    db.upsert_profile_graduation(
                        ds_b.qq_id,
                        grad_pct=-2.0,
                        grad_grade="",
                        grad_liupai="",
                        grad_model_ver=grad_ver,
                        grad_source_ts=float(ts),
                    )
                except Exception as exc:
                    logger.warning("回填毕业率失败 (qq=%s): %s", ds_b.qq_id, exc)

    # 2. 回填网易大神累充数据（独立来源：dashen_bindings + role_cache.ds_recharge）
    for ds_b, payload, ts in db.list_latest_recharge_snapshots():
        if not payload:
            continue
        cur = existing_map.get(ds_b.qq_id)
        need_ds = (
            cur is None
            or float(cur.get("recharge_updated_at") or 0.0) < ts
            or float(cur.get("recharge_amount") if cur.get("recharge_amount") is not None else -1.0) < 0
        )
        if need_ds:
            sync_from_recharge(
                ds_b.qq_id,
                payload,
                ts,
                fallback_role_id=ds_b.role_id,
                fallback_role_name=ds_b.role_name,
                fallback_role_avatar=ds_b.role_avatar,
            )
            stats["dashen"] += 1

    return stats


def sync_graduation_from_bundle(qq_id: int, data: dict[str, Any], source_ts: float) -> None:
    """根据最新角色数据本地计算并更新毕业率缓存（纯本地计算约 15ms，零网络开销）。"""
    if not data:
        return
    from app.graduation_engine import UnsupportedLiupaiError, evaluate_graduation

    grad_ver = get_grad_model_version_tag()
    try:
        report = evaluate_graduation(data)
        sync_from_graduation(qq_id, report, source_ts)
    except UnsupportedLiupaiError:
        db.upsert_profile_graduation(
            int(qq_id),
            grad_pct=-2.0,
            grad_grade="",
            grad_liupai="",
            grad_model_ver=grad_ver,
            grad_source_ts=float(source_ts),
        )
    except Exception as exc:
        logger.warning("同步毕业率公共画像失败 (qq=%s): %s", qq_id, exc)


async def sync_full_dashen_profile(
    binding: Any,
    *,
    force_role: bool = False,
    force_recharge: bool = False,
    recharge_ttl_sec: int = 24 * 3600,
) -> None:
    """
    为单个网易大神绑定账号同步完整五榜画像（造诣/风华/探索/毕业 + 脱敏累充）。
    用于扫码绑定后、/刷新 后或后台存量补全，单步异常静默兜底不中断主流程。
    """
    from app.dashen_api import dashen_api

    try:
        await dashen_api.get_role_bundle(binding, force_refresh=force_role)
    except Exception as exc:
        logger.warning("自动同步角色画像失败 (qq=%s): %s", binding.qq_id, exc)

    try:
        need_rc = force_recharge
        if not need_rc:
            cached_rc, _ = db.get_cache(binding.qq_id, "ds_recharge", recharge_ttl_sec)
            need_rc = cached_rc is None
        if need_rc:
            await dashen_api.get_recharge_amount(binding, force_refresh=True)
    except Exception as exc:
        logger.warning("自动同步累充画像失败 (qq=%s): %s", binding.qq_id, exc)


async def warmup_missing_dashen_profiles() -> dict[str, int]:
    """
    启动后低速错峰补全存量网易大神绑定玩家的五榜缓存（仅补全缺失角色或累充缓存的账号，间隔 1.5s 防频控）。
    """
    from app.dashen_api import dashen_api

    stats = {"checked": 0, "role_synced": 0, "recharge_synced": 0}
    try:
        await asyncio.sleep(3.0)
        await ensure_profiles_backfilled(compute_grad=True)
        bindings = db.list_dashen_bindings()
        for b in bindings:
            stats["checked"] += 1
            prof = db.get_profile_cache(b.qq_id) or {}
            need_role = float(prof.get("regional_updated_at") or 0.0) <= 0
            need_rc = float(prof.get("recharge_amount") if prof.get("recharge_amount") is not None else -1.0) < 0

            if not need_role and not need_rc:
                continue

            if need_role:
                try:
                    await dashen_api.get_role_bundle(b, force_refresh=False)
                    stats["role_synced"] += 1
                except Exception as exc:
                    logger.warning("启动补全角色五榜失败 (qq=%s): %s", b.qq_id, exc)
                await asyncio.sleep(1.5)

            if need_rc:
                try:
                    await dashen_api.get_recharge_amount(b, force_refresh=False)
                    stats["recharge_synced"] += 1
                except Exception as exc:
                    logger.warning("启动补全累充五榜失败 (qq=%s): %s", b.qq_id, exc)
                await asyncio.sleep(1.5)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("启动五榜缓存补全任务异常: %s", exc)
    return stats


async def ensure_profiles_backfilled(*, compute_grad: bool = True) -> dict[str, int]:
    """并发安全地回填网易大神存量公共画像缓存。"""
    async with _BACKFILL_LOCK:
        return await asyncio.to_thread(_backfill_sync_worker, compute_grad=compute_grad)


def _format_profile_row(row: dict[str, Any], dimension: str) -> dict[str, Any]:
    """统一将公共画像行转换为榜单条目，累充强制脱敏。"""
    mini_name = str(row.get("role_name") or "").strip()
    mini_av = str(row.get("role_avatar") or "").strip()
    ds_name = str(row.get("ds_role_name") or "").strip()
    ds_av = str(row.get("ds_role_avatar") or "").strip()

    display_name = mini_name or ds_name or "无名游侠"
    raw_av = mini_av or ds_av

    goose_raw = int(row.get("goose_raw") or 0)
    fashion_score = int(row.get("fashion_score") or 0)
    explore_score = int(row.get("explore_score") or 0)
    grad_pct = float(row.get("grad_pct") if row.get("grad_pct") is not None else -1.0)
    recharge_amount = float(row.get("recharge_amount") if row.get("recharge_amount") is not None else -1.0)

    return {
        "qq_id": int(row["qq_id"]),
        "role_name": display_name,
        "avatar_url": game_configs.get_avatar_url(raw_av) if raw_av else "",
        "club_name": str(row.get("club_name") or "").strip(),
        "school_name": str(row.get("school_name") or "").strip(),
        "liupai": str(row.get("liupai_label") or "").strip(),
        "icon1_url": str(row.get("icon1_url") or ""),
        "icon2_url": str(row.get("icon2_url") or ""),
        "goose_raw": goose_raw,
        "goose": goose_raw / 10000.0,
        "fashion_score": fashion_score,
        "fashion_name": str(row.get("fashion_name") or ""),
        "explore_score": explore_score,
        "grad_pct": grad_pct,
        "grad_adps": float(row.get("grad_adps") or 0.0),
        "grad_grade": str(row.get("grad_grade") or ""),
        "grad_liupai": str(row.get("grad_liupai") or ""),
        "recharge_sort": recharge_amount,  # 仅用于排序与生成指纹哈希，渲染层严禁直接展示
        "recharge_masked": mask_recharge_amount(recharge_amount),
        "regional_updated_at": float(row.get("regional_updated_at") or 0.0),
        "recharge_updated_at": float(row.get("recharge_updated_at") or 0.0),
    }


def get_ranked_entries(dimension: str) -> list[dict[str, Any]]:
    """从网易大神有效绑定玩家的公共画像缓存读取并按指定维度降序排序。"""
    rows = db.list_dashen_profile_caches()
    items: list[dict[str, Any]] = []
    for r in rows:
        it = _format_profile_row(r, dimension)
        if dimension == "goose" and it["goose_raw"] > 0:
            items.append(it)
        elif dimension == "fashion" and it["fashion_score"] > 0:
            items.append(it)
        elif dimension == "explore" and it["explore_score"] > 0:
            items.append(it)
        elif dimension == "graduation" and it["grad_pct"] >= 0:
            items.append(it)
        elif dimension == "recharge" and it["recharge_sort"] >= 0:
            items.append(it)

    if dimension == "goose":
        items.sort(key=lambda x: (-x["goose_raw"], x["qq_id"]))
    elif dimension == "fashion":
        items.sort(key=lambda x: (-x["fashion_score"], x["qq_id"]))
    elif dimension == "explore":
        items.sort(key=lambda x: (-x["explore_score"], x["qq_id"]))
    elif dimension == "graduation":
        items.sort(key=lambda x: (-round(x["grad_pct"], 4), x["qq_id"]))
    elif dimension == "recharge":
        items.sort(key=lambda x: (-x["recharge_sort"], x["qq_id"]))
    return items


def get_all_ranked_boards() -> dict[str, list[dict[str, Any]]]:
    """一次查询生成全部 5 大维度排行榜。"""
    return {dim: get_ranked_entries(dim) for dim in RANK_DIMENSIONS}


def format_rank_value(dimension: str, entry: dict[str, Any]) -> str:
    if dimension == "goose":
        return f"{float(entry.get('goose') or 0.0):.3f}鹅"
    if dimension == "fashion":
        return f"{int(entry.get('fashion_score') or 0):,}"
    if dimension == "explore":
        return f"{int(entry.get('explore_score') or 0):,}"
    if dimension == "graduation":
        return f"{float(entry.get('grad_pct') or 0.0):.2f}%"
    if dimension == "recharge":
        return str(entry.get("recharge_masked") or "未同步")
    return "-"


def format_rank_gap(dimension: str, upper_entry: dict[str, Any], my_entry: dict[str, Any]) -> str:
    """返回距上一名的差距描述；累充榜严格禁止返回精确差值，防止反推金额。"""
    if dimension == "recharge":
        return ""
    if dimension == "goose":
        gap = max(0.0, float(upper_entry["goose"]) - float(my_entry["goose"]))
        return f"{gap:.3f}鹅"
    if dimension == "fashion":
        gap = max(0, int(upper_entry["fashion_score"]) - int(my_entry["fashion_score"]))
        return f"{gap:,}"
    if dimension == "explore":
        gap = max(0, int(upper_entry["explore_score"]) - int(my_entry["explore_score"]))
        return f"{gap:,}"
    if dimension == "graduation":
        gap = max(0.0, float(upper_entry["grad_pct"]) - float(my_entry["grad_pct"]))
        return f"{gap:.2f}%"
    return ""


def resolve_rank_dimension(arg: str, cmd: str = "") -> str | None:
    """根据指令名与参数解析排行榜维度；返回 None 表示查五榜总览图。"""
    c = (cmd or "").strip().lower()
    a = (arg or "").strip().lower()

    cmd_map = {
        "造诣榜": "goose",
        "鹅力榜": "goose",
        "战力榜": "goose",
        "风华榜": "fashion",
        "外观榜": "fashion",
        "探索榜": "explore",
        "探索度榜": "explore",
        "毕业榜": "graduation",
        "毕业率榜": "graduation",
        "累充榜": "recharge",
        "充值榜": "recharge",
        "豪侠榜": "recharge",
        "氪金榜": "recharge",
    }
    if c in cmd_map:
        return cmd_map[c]

    if not a or a in ("总榜", "总览", "全部", "all", "sum", "summary"):
        return None

    for kws, dim in (
        (("造诣", "鹅力", "鹅", "战力", "goose"), "goose"),
        (("风华", "外观", "时装", "fashion"), "fashion"),
        (("探索", "explore"), "explore"),
        (("毕业", "grad"), "graduation"),
        (("累充", "充值", "豪侠", "氪金", "recharge"), "recharge"),
    ):
        if any(k in a for k in kws):
            return dim
    return None
