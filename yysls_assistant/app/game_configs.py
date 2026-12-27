from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from app.config import CONFIGS_CACHE_DIR, ensure_dirs

logger = logging.getLogger(__name__)

CDN_BASE = "https://www.yysls.cn/res/config/data/"

CONFIG_FILES: dict[str, str] = {
    "head": "head_s.json",
    "bg": "name_card_bg.txt",
    "school": "base_school.txt",
    "fashion": "fashion_level.txt",
    "kongfu": "kongfu.txt",
    "xinfa": "xinfa.txt",
    "qishu": "qishu.txt",
    "equip": "equip.txt",
    "equip_name": "equip_name.txt",
    "equip_suit": "equip_suit.txt",
    "equip_prop": "equip_prop.txt",
    "equip_tiaolv": "equip_tiaolv.txt",
    "equip_dingyin": "equip_dingyin.txt",
    "area_level": "area_level.txt",
}

# 区域 scores 字段与名称对照
REGION_SCORE_FIELDS: list[tuple[str, str]] = [
    ("scores67", "未央城"),
    ("scores62", "江南"),
    ("scores66", "青州"),
    ("scores64", "开封皇宫"),
    ("scores58", "清河"),
    ("scores59", "开封"),
    ("scores60", "河西"),
    ("scores61", "不见山"),
]

# 八大区域完整映射：(scores字段, first_region ID, 区域名称, 主题饰色 RGB)
REGION_DETAIL_META: list[tuple[str, str, str, tuple[int, int, int]]] = [
    ("scores67", "14", "未央城", (176, 134, 62)),
    ("scores62", "5", "江南", (66, 134, 136)),
    ("scores66", "13", "青州", (98, 114, 152)),
    ("scores64", "12", "开封皇宫", (174, 86, 76)),
    ("scores58", "1", "清河", (92, 138, 92)),
    ("scores59", "2", "开封", (184, 120, 56)),
    ("scores60", "8", "河西", (166, 112, 74)),
    ("scores61", "10", "不见山", (112, 102, 146)),
]

# 装备槽位号中文名
EQUIP_SLOT_NAMES: dict[str, str] = {
    "1": "主武器",
    "2": "副武器",
    "3": "冠",
    "4": "甲",
    "5": "胫甲",
    "8": "腕甲",
    "9": "玦",
    "10": "环",
    "11": "佩",
    "21": "弓箭",
    "105": "饰品",
}

# 12 大流派简称 -> 完整中文流派名
LIUPAI_FULL_NAMES: dict[str, str] = {
    "虹": "鸣金·虹",
    "影": "鸣金·影",
    "霆": "鸣金·霆",
    "威": "裂石·威",
    "钧": "裂石·钧",
    "霄": "裂石·霄",
    "玉": "牵丝·玉",
    "霖": "牵丝·霖",
    "翊": "牵丝·翊",
    "风": "破竹·风",
    "尘": "破竹·尘",
    "鸢": "破竹·鸢",
    "樽": "破竹·樽",
}


def resolve_liupai_label(main_lp: str, sub_lp: str) -> str:
    m = (main_lp or "").strip()
    s = (sub_lp or "").strip()
    if m and s:
        if m == s:
            return LIUPAI_FULL_NAMES.get(m, m)
        return f"{LIUPAI_FULL_NAMES.get(m, m)} / {s}"
    only = m or s
    return LIUPAI_FULL_NAMES.get(only, only) if only else "无流派"


META_FILE = CONFIGS_CACHE_DIR / "_meta.json"


def decode_yysls_config(raw: str) -> Any:
    """通用解码 www.yysls.cn/res/config/data/ 下的混淆 .txt / .json 配置表"""
    s = raw.strip()
    if s.startswith("{"):
        obj = json.loads(s)
        if isinstance(obj, dict) and isinstance(obj.get("data"), str):
            s = obj["data"].strip()
        else:
            return obj
    rev = s[1:][::-1]
    b64 = "".join(ch for i, ch in enumerate(rev) if (i + 1) % 100 != 0)
    return json.loads(base64.b64decode(b64).decode("utf-8"))


class GameConfigRepository:
    """管理全部 14 张官网静态配置表的下载、解码、本地缓存与字典查询"""

    def __init__(self) -> None:
        ensure_dirs()
        self._data: dict[str, Any] = {}
        self._last_updated: str = ""
        self._last_updated_ts: float = 0.0
        self._refresh_lock: asyncio.Lock | None = None
        self._load_from_disk()

    def _load_from_disk(self) -> None:
        if META_FILE.exists():
            try:
                meta = json.loads(META_FILE.read_text(encoding="utf-8"))
                self._last_updated = str(meta.get("updated_at") or "")
                self._last_updated_ts = float(meta.get("updated_ts") or 0.0)
            except Exception:
                pass
        for key in CONFIG_FILES:
            p = CONFIGS_CACHE_DIR / f"{key}.json"
            if p.exists():
                try:
                    self._data[key] = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    pass

    def is_ready(self) -> bool:
        return all(k in self._data for k in ("head", "bg", "school", "fashion", "kongfu", "xinfa", "qishu", "equip"))

    def is_stale(self, max_age_hours: float = 24.0) -> bool:
        if not self.is_ready():
            return True
        return (time.time() - self._last_updated_ts) > max_age_hours * 3600

    async def ensure_fresh(self, max_age_hours: float = 24.0) -> None:
        """确保静态配置表已加载且未过期（带异步锁防并发重复拉取）"""
        if not self.is_stale(max_age_hours):
            return
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        async with self._refresh_lock:
            if self.is_stale(max_age_hours):
                await self.refresh_all(force=False)

    async def refresh_all(self, force: bool = False) -> dict[str, Any]:
        if not force and not self.is_stale():
            return self.get_summary()

        ensure_dirs()
        ok_count = 0
        errors: list[str] = []

        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            async def fetch_one(key: str, fname: str) -> None:
                nonlocal ok_count
                try:
                    resp = await client.get(CDN_BASE + fname)
                    resp.raise_for_status()
                    parsed = decode_yysls_config(resp.text)
                    self._data[key] = parsed
                    (CONFIGS_CACHE_DIR / f"{key}.json").write_text(
                        json.dumps(parsed, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    ok_count += 1
                except Exception as exc:
                    msg = f"{fname}: {exc}"
                    errors.append(msg)
                    logger.warning("拉取配置表失败 %s", msg)

            await asyncio.gather(*(fetch_one(k, f) for k, f in CONFIG_FILES.items()))

        if ok_count > 0:
            self._last_updated_ts = time.time()
            self._last_updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            META_FILE.write_text(
                json.dumps(
                    {"updated_at": self._last_updated, "updated_ts": self._last_updated_ts},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

        summary = self.get_summary()
        summary["errors"] = errors
        return summary

    def get_summary(self) -> dict[str, Any]:
        counts = {k: len(self._data[k]) if k in self._data else 0 for k in CONFIG_FILES}
        return {
            "ready": self.is_ready(),
            "updated_at": self._last_updated,
            "counts": counts,
            "total_tables": len(CONFIG_FILES),
            "loaded_tables": sum(1 for v in counts.values() if v > 0),
        }

    # ---------- 便捷查表方法 ----------

    def get_avatar_url(self, avatar_id: str | int | None) -> str:
        item = (self._data.get("head") or {}).get(str(avatar_id or "")) or {}
        return str(item.get("pic_url") or "")

    def get_bg_info(self, bg_id: str | int | None) -> dict[str, Any]:
        return (self._data.get("bg") or {}).get(str(bg_id or "")) or {}

    def get_school_info(self, school_id: str | int | None) -> dict[str, Any]:
        return (self._data.get("school") or {}).get(str(school_id or "")) or {}

    def get_fashion_level(self, fashion_score: int) -> dict[str, Any]:
        levels = self._data.get("fashion") or []
        matched: dict[str, Any] = {}
        for item in levels:
            raw_score = item.get("score")
            threshold = int(raw_score) if str(raw_score or "").isdigit() else 0
            if fashion_score >= threshold:
                matched = item
        return matched

    def get_kongfu(self, kongfu_id: str | int | None) -> dict[str, Any]:
        return (self._data.get("kongfu") or {}).get(str(kongfu_id or "")) or {}

    def get_xinfa(self, xinfa_id: str | int | None) -> dict[str, Any]:
        return (self._data.get("xinfa") or {}).get(str(xinfa_id or "")) or {}

    def get_qishu(self, qishu_id: str | int | None) -> dict[str, Any]:
        return (self._data.get("qishu") or {}).get(str(qishu_id or "")) or {}

    def get_equip(self, equip_id: str | int | None) -> dict[str, Any]:
        k = str(equip_id or "")
        equip_map = self._data.get("equip") or {}
        base = dict(equip_map.get(k) or {})
        extra = (self._data.get("equip_name") or {}).get(k) or {}
        if extra.get("name") and not base.get("name"):
            base["name"] = extra["name"]
        if extra.get("equip_level") is not None:
            base["equip_level"] = extra["equip_level"]

        # 兜底：部分「归燕 / 试用」等变体装备仅在 equip_name.txt 中有名称、equip.txt 中缺图标，
        # 按装备名或去掉「·后缀」后的基础名自动从 equip.txt 回填同款图标
        if base.get("name") and not (base.get("icon_url") or base.get("long_icon_url")):
            full_name = str(base["name"]).strip()
            base_name = full_name.split("·", 1)[0].strip()
            fallback_item = None
            for cand in equip_map.values():
                if not isinstance(cand, dict):
                    continue
                cname = str(cand.get("name") or "").strip()
                if cname == full_name and (cand.get("icon_url") or cand.get("long_icon_url")):
                    fallback_item = cand
                    break
                if fallback_item is None and base_name and cname == base_name and (cand.get("icon_url") or cand.get("long_icon_url")):
                    fallback_item = cand
            if fallback_item:
                if fallback_item.get("icon_url"):
                    base["icon_url"] = fallback_item["icon_url"]
                if fallback_item.get("long_icon_url"):
                    base["long_icon_url"] = fallback_item["long_icon_url"]
        return base

    def get_suit(self, suit_id: str | int | None) -> dict[str, Any]:
        return (self._data.get("equip_suit") or {}).get(str(suit_id or "")) or {}

    def format_prop(self, prop_key: str, value: float | int) -> tuple[str, str]:
        info = (self._data.get("equip_prop") or {}).get(prop_key) or {}
        cn = str(info.get("prop_name_cn") or prop_key)
        fmt = str(info.get("show_class_attrs_form") or "{0:.1f}")
        try:
            val_str = fmt.format(float(value))
        except Exception:
            val_str = str(value)
        return cn, val_str

    def format_affix(
        self,
        affix_id: str | int,
        value: float,
        *,
        force_dingyin: bool = False,
    ) -> tuple[str, str, bool]:
        """返回 (词条中文描述, 格式化数值, 是否为定音词条)"""
        k = str(affix_id)
        tiaolv_map = self._data.get("equip_tiaolv") or {}
        dingyin_map = self._data.get("equip_dingyin") or {}

        info = None if force_dingyin else tiaolv_map.get(k)
        is_dingyin = False
        if not info:
            info = dingyin_map.get(k)
            is_dingyin = info is not None

        # 兜底 1：官网 equip_dingyin.txt 偶尔漏配新高阶定音（如 120 阶 330701/330702/330703），
        # 按 6 位定音 ID 前两位逐档向下回退匹配同后缀词条（330701 -> 320701 外功穿透）
        if not info and len(k) == 6 and k.isdigit():
            prefix2 = int(k[:2])
            suffix4 = k[2:]
            for step in (1, 2, 3):
                cand = dingyin_map.get(f"{prefix2 - step:02d}{suffix4}")
                if cand:
                    info = cand
                    is_dingyin = True
                    break

        # 兜底 2：若未来新高阶 8 位调律词条暂未同步，按前三位 -5 向下回退（如 126xxxxx -> 121xxxxx）
        if not info and not force_dingyin and len(k) == 8 and k.isdigit():
            prefix3 = int(k[:3])
            suffix5 = k[3:]
            for step in (5, 10):
                cand = tiaolv_map.get(f"{prefix3 - step}{suffix5}")
                if cand:
                    info = cand
                    is_dingyin = False
                    break

        if force_dingyin:
            is_dingyin = True

        if not info:
            return f"词条#{k}", f"{value:.2f}", is_dingyin

        desc = str(info.get("affix_des") or f"词条#{k}")
        fmt = str(info.get("value_show_form") or "{0:.1f}")
        try:
            val_str = fmt.format(float(value))
        except Exception:
            val_str = str(value)
        return desc, val_str, is_dingyin

    def get_third_to_first_region_map(self) -> dict[str, str]:
        """返回三级子区域 ID -> 一级大区 ID 的映射（来自 area_level.txt）"""
        rows = self._data.get("area_level") or []
        mapping: dict[str, str] = {}
        for item in rows:
            if isinstance(item, dict) and item.get("third_region") is not None and item.get("first_region") is not None:
                mapping[str(item["third_region"])] = str(item["first_region"])
        return mapping


game_configs = GameConfigRepository()
