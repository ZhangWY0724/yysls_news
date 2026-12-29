from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.config import BASE_DIR, ICONS_CACHE_DIR, RENDERS_DIR, ensure_dirs
from app.game_configs import (
    EQUIP_SLOT_NAMES,
    REGION_DETAIL_META,
    REGION_SCORE_FIELDS,
    game_configs,
    resolve_liupai_label,
)

logger = logging.getLogger(__name__)

# 古风水墨配色
BG_PAPER = (239, 236, 229)       # 宣纸米灰底
BG_CARD = (255, 255, 255)        # 卡片纯白
BG_INK = (33, 35, 40)            # 墨色卷轴底
BG_INK_CARD = (45, 48, 54)       # 深灰内卡片
BG_SUB = (246, 245, 242)         # 浅米灰
BORDER_LIGHT = (224, 220, 212)
BORDER_DARK = (66, 70, 78)

TEXT_DARK = (26, 28, 32)
TEXT_SUB = (96, 100, 108)
TEXT_MUTED = (142, 146, 154)
TEXT_WHITE = (248, 247, 244)
TEXT_GOLD = (229, 187, 106)
TEXT_GOLD_DARK = (176, 126, 36)
TEXT_BLUE = (45, 134, 204)
TEXT_RED = (188, 62, 62)

CARD_W = 800
PAD = 24
INNER_W = CARD_W - PAD * 2
RENDER_SCALE = 2  # 2x 视网膜高清超采样（物理宽 1600px），避免 QQ 压图与小字基线失真
RENDER_CACHE_VER = "2x_v5"  # 渲染样式版本号，升级视觉排版或配置表结构时修改此值即可自动失效旧 PNG 缓存
RENDER_META_FILE = RENDERS_DIR / "_render_meta.json"
EXPLORE_BG_DIR = BASE_DIR / "assets" / "explore_bg"

REGION_BG_FILES: dict[str, str] = {
    "14": "top_weiyangcheng.png",
    "5": "top_jiangnan.jpg",
    "13": "top_qingzhou.png",
    "12": "top_kaifenghuanggong.png",
    "1": "top_qinghe.png",
    "2": "top_kaifeng.png",
    "8": "top_hexi.png",
    "10": "top_bujianshan.png",
}

WULINLU_ITEMS: list[tuple[str, str]] = [
    ("3", "镇守"),
    ("1", "侠迹"),
    ("2", "众生"),
    ("6", "万事知"),
    ("5", "据点"),
    ("7", "野外首领"),
]

_REGION_BG_MEM_CACHE: dict[str, Image.Image] = {}


def _load_region_bg(fr_id: str) -> Image.Image | None:
    """从本地静态目录加载对应区域官方风景图（离线秒读，带内存缓存）"""
    if fr_id in _REGION_BG_MEM_CACHE:
        return _REGION_BG_MEM_CACHE[fr_id]
    fn = REGION_BG_FILES.get(str(fr_id))
    if not fn:
        return None
    p = EXPLORE_BG_DIR / fn
    if not p.exists():
        return None
    try:
        im = Image.open(p).convert("RGBA")
        _REGION_BG_MEM_CACHE[fr_id] = im
        return im
    except Exception:
        return None


def _paste_slanted_region_bg(
    surface: _HiDPICanvas,
    bg_img: Image.Image | None,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    slant: int = 44,
    radius_tr: int = 13,
    fallback_rgb: tuple[int, int, int] = (118, 128, 146),
) -> None:
    """在指定矩形区域绘制左斜切风景图 + 右上角文字可读暗角 + 金色斜边装饰线"""
    s = surface.s
    pw = max(1, int(round((x2 - x1) * s)))
    ph = max(1, int(round((y2 - y1) * s)))
    sl = int(round(slant * s))
    rad = int(round(radius_tr * s))

    if bg_img is not None:
        fitted = ImageOps.fit(bg_img.convert("RGBA"), (pw, ph), method=Image.Resampling.LANCZOS)
    else:
        fitted = Image.new("RGBA", (pw, ph), (*fallback_rgb, 255))

    # 顶部轻微暗角渐变，确保右上角「6级·名震一方」白色文字在浅色天空背景上清晰锐利
    grad = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    top_fade_h = min(ph, int(52 * s))
    for row in range(top_fade_h):
        alpha = int(115 * (1.0 - row / max(1, top_fade_h)) ** 1.4)
        gd.line([(0, row), (pw, row)], fill=(18, 22, 28, alpha))
    fitted = Image.alpha_composite(fitted, grad)

    # 构造 2x 高清斜切 + 右上圆角蒙版（先画 2x 超采样蒙版再缩小，斜边完全无锯齿）
    aa = 2
    mw, mh = pw * aa, ph * aa
    mask_hi = Image.new("L", (mw, mh), 0)
    md = ImageDraw.Draw(mask_hi)
    # 先画整块带右上圆角的形状，再把左上角斜切掉
    md.rectangle([(0, 0), (mw, mh)], fill=255)
    # 右上角圆角裁切
    if rad > 0:
        r_aa = rad * aa
        md.rectangle([(mw - r_aa, 0), (mw, r_aa)], fill=0)
        md.ellipse([(mw - r_aa * 2, 0), (mw, r_aa * 2)], fill=255)
    # 左上角三角形斜切透明（左边底部保留，顶部往右缩 slant）
    md.polygon([(0, 0), (sl * aa, 0), (0, mh)], fill=0)
    mask = mask_hi.resize((pw, ph), Image.Resampling.LANCZOS)

    surface.image.paste(fitted, (int(round(x1 * s)), int(round(y1 * s))), mask)

    # 沿着斜切边绘制柔和金色水墨双斜线（还原小程序卡片斜切金边质感）
    surface.draw.line([(x1 + slant - 2, y1), (x1 - 2, y2)], fill=(228, 206, 160, 235), width=5)
    surface.draw.line([(x1 + slant + 1, y1), (x1 + 1, y2)], fill=(184, 146, 74, 255), width=2)


def _build_explore_regions(
    role_data: dict[str, Any],
    explore_data: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """聚合八大区域探索度、四项采集明细与武林录 6 项进度"""
    third_src = (explore_data or {}).get("exploreThirdRegionCollect") or role_data.get("exploreThirdRegionCollect") or {}
    t2f = game_configs.get_third_to_first_region_map()
    agg_by_first: dict[str, dict[str, int]] = {}
    for ctype, region_map in third_src.items():
        if not isinstance(region_map, dict):
            continue
        for tr_id, cnt in region_map.items():
            fr = t2f.get(str(tr_id))
            if not fr:
                continue
            bucket = agg_by_first.setdefault(fr, {})
            bucket[str(ctype)] = bucket.get(str(ctype), 0) + int(cnt or 0)

    first_collect = (explore_data or {}).get("firstRegionCollect") or {}

    region_cards: list[dict[str, Any]] = []
    totals = {"score": 0, "box": 0, "qiqiao": 0, "cat": 0, "miao": 0}

    for score_key, fr_id, name, accent in REGION_DETAIL_META:
        score = int(role_data.get(score_key) or 0)
        counts = agg_by_first.get(fr_id, {})
        box_cnt = counts.get("9", 0) + counts.get("45", 0)
        qiqiao_cnt = counts.get("10", 0)
        cat_cnt = counts.get("5", 0)
        miao_cnt = counts.get("4", 0)

        fr_stats = first_collect.get(fr_id) or {}
        wulinlu: list[dict[str, Any]] = []
        pers: list[float] = []
        for w_key, w_label in WULINLU_ITEMS:
            st = fr_stats.get(w_key) if isinstance(fr_stats, dict) else None
            if isinstance(st, dict) and st.get("per") is not None:
                try:
                    per_val = min(1.0, max(0.0, float(st["per"])))
                    pers.append(per_val)
                    wulinlu.append(
                        {
                            "key": w_key,
                            "label": w_label,
                            "per": per_val,
                            "pct_int": int(per_val * 100 + 1e-6),
                            "has_data": True,
                        }
                    )
                    continue
                except Exception:
                    pass
            wulinlu.append({"key": w_key, "label": w_label, "per": 0.0, "pct_int": -1, "has_data": False})

        avg_per = (sum(pers) / len(pers)) if pers else min(1.0, score / 20000.0)
        badge_text, badge_color = _region_level_badge(score)
        region_cards.append(
            {
                "fr_id": fr_id,
                "name": name,
                "score": score,
                "accent": accent,
                "badge_text": badge_text,
                "badge_color": badge_color,
                "avg_per": avg_per,
                "box": box_cnt,
                "qiqiao": qiqiao_cnt,
                "cat": cat_cnt,
                "miao": miao_cnt,
                "wulinlu": wulinlu,
            }
        )
        totals["score"] += score
        totals["box"] += box_cnt
        totals["qiqiao"] += qiqiao_cnt
        totals["cat"] += cat_cnt
        totals["miao"] += miao_cnt

    return region_cards, totals


class _RenderCache:
    """按数据同步时间戳/快照指纹复用已渲染的 PNG，同一份未过期缓存零 CPU 重复绘制"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._meta: dict[str, str] = {}
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if RENDER_META_FILE.exists():
            try:
                raw = json.loads(RENDER_META_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._meta = {str(k): str(v) for k, v in raw.items()}
            except Exception:
                self._meta = {}

    def get(self, out_path: Path, cache_key: str) -> Path | None:
        if not cache_key:
            return None
        with self._lock:
            self._ensure_loaded()
            if self._meta.get(out_path.name) == cache_key and out_path.exists() and out_path.stat().st_size > 1024:
                return out_path
        return None

    def put(self, out_path: Path, cache_key: str) -> None:
        if not cache_key:
            return
        with self._lock:
            self._ensure_loaded()
            self._meta[out_path.name] = cache_key
            try:
                ensure_dirs()
                RENDER_META_FILE.write_text(
                    json.dumps(self._meta, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass


_render_cache = _RenderCache()


def _find_font(bold: bool = False) -> tuple[str | None, int]:
    """自动查找中文字体；若为 Noto CJK .ttc 合集则优先锁定简体中文 (SC) 索引，避免日文字形错位"""
    fonts_dir = BASE_DIR / "fonts"
    candidates = (
        [
            str(fonts_dir / "msyhbd.ttc"),
            str(fonts_dir / "bold.ttf"),
            str(fonts_dir / "bold.otf"),
            r"C:\Windows\Fonts\msyhbd.ttc",
            r"C:\Windows\Fonts\simhei.ttf",
            r"C:\Windows\Fonts\NotoSansSC-VF.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc",
        ]
        if bold
        else [
            str(fonts_dir / "msyh.ttc"),
            str(fonts_dir / "regular.ttf"),
            str(fonts_dir / "regular.otf"),
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\NotoSansSC-VF.ttf",
            r"C:\Windows\Fonts\simhei.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
            "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc",
        ]
    )
    for p in candidates:
        if not Path(p).exists():
            continue
        idx = 0
        if p.lower().endswith(".ttc"):
            for try_idx in range(6):
                try:
                    f = ImageFont.truetype(p, 24, index=try_idx)
                    fname = " ".join(str(x) for x in f.getname()).upper()
                    if "SC" in fname or "SIMPLIFIED" in fname or "YAHEI" in fname or "微软雅黑" in fname:
                        idx = try_idx
                        break
                except Exception:
                    break
        return p, idx
    return None, 0


class _Fonts:
    def __init__(self) -> None:
        self._reg, self._reg_idx = _find_font(False)
        b_path, b_idx = _find_font(True)
        self._bold, self._bold_idx = (b_path, b_idx) if b_path else (self._reg, self._reg_idx)
        self._cache: dict[tuple[bool, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}

    def get(self, size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        phys_size = max(12, int(round(size * RENDER_SCALE)))
        key = (bold, phys_size)
        if key not in self._cache:
            path, idx = (self._bold, self._bold_idx) if bold else (self._reg, self._reg_idx)
            try:
                self._cache[key] = ImageFont.truetype(path, phys_size, index=idx) if path else ImageFont.load_default()
            except Exception:
                self._cache[key] = ImageFont.load_default()
        return self._cache[key]


fonts = _Fonts()


def _tw(text: str, font: Any) -> float:
    """返回逻辑坐标系下的文本宽度（已除以 RENDER_SCALE）"""
    if not text:
        return 0.0
    try:
        return float(font.getlength(text)) / RENDER_SCALE
    except Exception:
        b = font.getbbox(text)
        return float(b[2] - b[0]) / RENDER_SCALE


def _trunc(text: str, font: Any, max_w: int) -> str:
    if _tw(text, font) <= max_w:
        return text
    out = ""
    ew = _tw("...", font)
    for ch in text:
        if _tw(out + ch, font) + ew > max_w:
            break
        out += ch
    return out + "..."


def _rounded(img: Image.Image, radius: int) -> Image.Image:
    rgba = img.convert("RGBA")
    mask = Image.new("L", rgba.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([(0, 0), (rgba.width - 1, rgba.height - 1)], radius=radius, fill=255)
    out = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    out.paste(rgba, (0, 0), mask)
    return out


class _HiDPIDraw:
    """将逻辑坐标自动映射到 RENDER_SCALE 倍物理画布的绘图封装"""

    def __init__(self, img: Image.Image, scale: int = RENDER_SCALE) -> None:
        self._draw = ImageDraw.Draw(img)
        self._s = scale

    def _pts(self, xy: list[tuple[float, float]]) -> list[tuple[float, float]]:
        s = self._s
        return [(x * s, y * s) for x, y in xy]

    def rounded_rectangle(
        self,
        xy: list[tuple[float, float]],
        radius: int = 0,
        fill: Any = None,
        outline: Any = None,
        width: int = 1,
    ) -> None:
        self._draw.rounded_rectangle(
            self._pts(xy),
            radius=int(round(radius * self._s)),
            fill=fill,
            outline=outline,
            width=max(1, int(round(width * self._s))) if outline is not None else 0,
        )

    def rectangle(self, xy: list[tuple[float, float]], fill: Any = None, outline: Any = None, width: int = 1) -> None:
        self._draw.rectangle(
            self._pts(xy),
            fill=fill,
            outline=outline,
            width=max(1, int(round(width * self._s))) if outline is not None else 0,
        )

    def line(self, xy: list[tuple[float, float]], fill: Any = None, width: int = 1) -> None:
        self._draw.line(self._pts(xy), fill=fill, width=max(1, int(round(width * self._s))))

    def ellipse(self, xy: list[tuple[float, float]], fill: Any = None, outline: Any = None, width: int = 1) -> None:
        self._draw.ellipse(
            self._pts(xy),
            fill=fill,
            outline=outline,
            width=max(1, int(round(width * self._s))) if outline is not None else 0,
        )

    def polygon(self, xy: list[tuple[float, float]], fill: Any = None, outline: Any = None) -> None:
        self._draw.polygon(self._pts(xy), fill=fill, outline=outline)

    def text(self, xy: tuple[float, float], text: str, font: Any = None, fill: Any = None) -> None:
        self._draw.text((xy[0] * self._s, xy[1] * self._s), text, font=font, fill=fill)


class _HiDPICanvas:
    """2x 视网膜高清画布容器"""

    def __init__(self, logical_w: int, logical_h: int, bg_rgba: tuple[int, int, int, int]) -> None:
        self.s = RENDER_SCALE
        self.image = Image.new("RGBA", (logical_w * self.s, logical_h * self.s), bg_rgba)
        self.draw = _HiDPIDraw(self.image, self.s)

    def paste_fit(self, img: Image.Image, xy: tuple[int, int], size: tuple[int, int], radius: int = 0) -> None:
        pw, ph = int(round(size[0] * self.s)), int(round(size[1] * self.s))
        fitted = ImageOps.fit(img.convert("RGBA"), (pw, ph), method=Image.Resampling.LANCZOS)
        if radius > 0:
            fitted = _rounded(fitted, int(round(radius * self.s)))
        self.image.paste(fitted, (int(round(xy[0] * self.s)), int(round(xy[1] * self.s))), fitted)

    def paste_resize(self, img: Image.Image, xy: tuple[int, int], size: tuple[int, int], radius: int = 0) -> None:
        pw, ph = max(1, int(round(size[0] * self.s))), max(1, int(round(size[1] * self.s)))
        resized = img.convert("RGBA").resize((pw, ph), Image.Resampling.LANCZOS)
        if radius > 0:
            resized = _rounded(resized, int(round(radius * self.s)))
        self.image.paste(resized, (int(round(xy[0] * self.s)), int(round(xy[1] * self.s))), resized)

    def paste_vgrad(
        self,
        y_start: int,
        height: int,
        rgb: tuple[int, int, int],
        max_alpha: int,
        power: float,
        reverse: bool = False,
    ) -> None:
        pw = self.image.width
        ph = max(2, int(round(height * self.s)))
        grad = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        gd = ImageDraw.Draw(grad)
        denom = float(ph - 1)
        for y_i in range(ph):
            t = (1.0 - y_i / denom) if reverse else (y_i / denom)
            alpha = int(max_alpha * (t ** power))
            gd.line([(0, y_i), (pw, y_i)], fill=(*rgb, alpha))
        self.image.alpha_composite(grad, (0, int(round(y_start * self.s))))

    def save_png(self, out_path: Path) -> Path:
        self.image.convert("RGB").save(out_path, format="PNG", optimize=True)
        return out_path


async def _fetch_cached_images(urls: set[str]) -> dict[str, Image.Image]:
    """带本地磁盘缓存的并发图标/背景下载器，重复渲染几乎零网络耗时"""
    ensure_dirs()
    result: dict[str, Image.Image] = {}
    to_fetch: list[tuple[str, Path]] = []

    for u in urls:
        if not u or not u.startswith("http"):
            continue
        h = hashlib.md5(u.encode("utf-8")).hexdigest()
        cache_path = ICONS_CACHE_DIR / f"{h}.png"
        if cache_path.exists():
            try:
                im = Image.open(cache_path)
                im.load()
                result[u] = im.convert("RGBA")
                continue
            except Exception:
                pass
        to_fetch.append((u, cache_path))

    if not to_fetch:
        return result

    sem = asyncio.Semaphore(10)

    async def download_one(client: httpx.AsyncClient, url: str, path: Path) -> None:
        async with sem:
            for attempt in range(2):
                try:
                    r = await client.get(url)
                    r.raise_for_status()
                    im = Image.open(io.BytesIO(r.content)).convert("RGBA")
                    im.save(path, format="PNG")
                    result[url] = im
                    return
                except Exception as exc:
                    if attempt == 0:
                        await asyncio.sleep(0.35)
                    else:
                        logger.debug("下载图标失败 %s: %s", url, exc)

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        await asyncio.gather(*(download_one(client, u, p) for u, p in to_fetch))
    return result


def _fmt_pct(val: Any) -> str:
    try:
        return f"{float(val) * 100:.1f}%"
    except Exception:
        return "0.0%"


def _fmt_num(val: Any, digits: int = 1) -> str:
    try:
        v = float(val)
        return f"{v:.{digits}f}"
    except Exception:
        return str(val or "0")


async def render_role_card(data: dict[str, Any], qq_id: int, fetched_at: float, force: bool = False) -> Path:
    """绘制国风宣纸画卷风格《燕云十六声》角色名片与当前备战长图"""
    ensure_dirs()
    out_path = RENDERS_DIR / f"role_{qq_id}.png"
    cache_key = f"{RENDER_CACHE_VER}|role|{qq_id}|{fetched_at:.3f}" if fetched_at > 0 else ""
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    await game_configs.ensure_fresh()

    role_name = str(data.get("roleName") or "无名游侠")
    role_id = str(data.get("roleId") or "")
    level = int(data.get("level") or 0)
    avatar_url = game_configs.get_avatar_url(data.get("roleAvatar"))
    bg_url = str(data.get("customizeBg") or game_configs.get_bg_info(data.get("bg")).get("pic_url") or "")
    school_info = game_configs.get_school_info(data.get("school"))
    school_name = str(school_info.get("name") or "")
    club_name = str(data.get("clubName") or "")
    cr_day = int((data.get("roleBaseInfoVo") or {}).get("crDay") or 0)

    online_h = round(int(data.get("onlineTime") or 0) / 3600.0, 1)
    max_goose = int(data.get("maxXiuWeiKungFu") or 0) / 10000.0
    cur_goose = int(data.get("xiuWeiKungFu") or 0) / 10000.0
    fashion_score = int(data.get("fashionScore") or 0)
    fashion_info = game_configs.get_fashion_level(fashion_score)
    fashion_name = str(fashion_info.get("name") or "")

    merge1 = data.get("merge1Vo") or {}
    is_dashen_src = data.get("_source") == "dashen" or not merge1
    xinli_val, xinli_max = int(merge1.get("xinliVal") or 0), int(merge1.get("xinliMaxVal") or 600)
    tili_val, tili_max = int(merge1.get("tiliVal") or 0), int(merge1.get("tiliMaxVal") or 2500)
    achievement_cnt = int(data.get("achievementCount") or 0)
    xiuwei_explore = int(data.get("xiuweiExplore") or 0)

    # 双武学 + 主副武器
    kf_main = game_configs.get_kongfu(data.get("kongfuMain"))
    kf_sub = game_configs.get_kongfu(data.get("kongfuSub"))
    kf_main_lv = int(data.get("kongMainLevel") or 0)
    kf_sub_lv = int(data.get("kongSubLevel") or 0)

    wear_equips = data.get("wearEquips") or {}
    eq_main = game_configs.get_equip(wear_equips.get("1"))
    eq_sub = game_configs.get_equip(wear_equips.get("2"))

    # 4 心法
    xinfa_ranks = data.get("xinfaInfo") or {}
    xinfa_slots = list(data.get("passiveSlots") or [])[:4]
    xinfa_items = []
    for xid in xinfa_slots:
        info = game_configs.get_xinfa(xid)
        rank = int((xinfa_ranks.get(str(xid)) or {}).get("rank") or 0)
        xinfa_items.append({"id": xid, "info": info, "rank": rank})

    # 8 奇术
    qs_map = data.get("battleQs") or {}
    qs_lv = data.get("battleQsLevel") or {}
    qishu_items = []
    for slot_idx in range(1, 9):
        qid = qs_map.get(str(slot_idx))
        info = game_configs.get_qishu(qid) if qid else {}
        lv = int(qs_lv.get(str(qid)) or 0) if qid else 0
        qishu_items.append({"slot": slot_idx, "id": qid, "info": info, "level": lv})

    # 八大区域探索度
    region_list = [(sname, int(data.get(skey) or 0)) for skey, sname in REGION_SCORE_FIELDS]
    total_explore = sum(v for _, v in region_list)
    max_explore = max([v for _, v in region_list] or [1])

    # 收集全部需下载图片 URL
    urls: set[str] = set()
    for u in (
        avatar_url,
        bg_url,
        kf_main.get("pic_url"),
        kf_sub.get("pic_url"),
        eq_main.get("long_icon_url"),
        eq_main.get("icon_url"),
        eq_sub.get("long_icon_url"),
        eq_sub.get("icon_url"),
    ):
        if u:
            urls.add(str(u))
    for xf in xinfa_items:
        if xf["info"].get("icon_url"):
            urls.add(str(xf["info"]["icon_url"]))
    for qs in qishu_items:
        if qs["info"].get("pic_url"):
            urls.add(str(qs["info"]["pic_url"]))

    imgs = await _fetch_cached_images(urls)

    # ---------- 统一宣纸玉白 + 墨玉图标框 + 鎏金细线布局 ----------
    paper_bg = (243, 240, 234)
    ink_badge = (42, 46, 54)
    gold_line = (206, 174, 114)
    warm_tile = (248, 246, 241)

    banner_h = 286
    stats_h = 98
    kongfu_section_h = 160
    xinfa_h = 202
    qishu_h = 216
    region_h = 180
    footer_h = 46

    total_h = (
        banner_h
        + 12
        + stats_h
        + 14
        + kongfu_section_h
        + 14
        + xinfa_h
        + 14
        + qishu_h
        + 14
        + region_h
        + footer_h
    )

    surface = _HiDPICanvas(CARD_W, total_h, (*paper_bg, 255))
    draw = surface.draw

    def draw_section_title(x: int, y_pos: int, title: str, right_badge: str = "") -> None:
        # 左侧精致鎏金竖饰条 + 标题
        draw.rounded_rectangle([(x, y_pos + 3), (x + 4, y_pos + 22)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
        draw.text((x + 12, y_pos), title, font=fonts.get(19, bold=True), fill=TEXT_DARK)
        if right_badge:
            bf = fonts.get(13, bold=True)
            bw = int(_tw(right_badge, bf)) + 18
            bx = CARD_W - PAD - 16 - bw
            draw.rounded_rectangle([(bx, y_pos + 1), (bx + bw, y_pos + 25)], radius=12, fill=(246, 241, 232, 255))
            draw.text((bx + 9, y_pos + 4), right_badge, font=bf, fill=TEXT_GOLD_DARK)

    # 1. 顶部通透全景名片 Banner（完整展示名片背景，底部柔化衔接）
    bg_im = imgs.get(bg_url)
    if bg_im is not None:
        surface.paste_fit(bg_im, (0, 0), (CARD_W, banner_h))
    else:
        draw.rectangle([(0, 0), (CARD_W, banner_h)], fill=(66, 62, 70, 255))

    # 顶部极浅暗角（让顶部小胶囊清晰，不遮画面主体）
    surface.paste_vgrad(0, 68, (20, 22, 26), max_alpha=105, power=1.4, reverse=True)

    # 底部细腻羽化渐变过渡到宣纸底色
    surface.paste_vgrad(banner_h - 156, 156, paper_bg, max_alpha=255, power=1.55, reverse=False)

    # 左上角极简水印标签
    brand_txt = "燕云十六声 · 游侠名片"
    bf_top = fonts.get(14, bold=True)
    bw_top = int(_tw(brand_txt, bf_top)) + 24
    draw.rounded_rectangle([(PAD, 16), (PAD + bw_top, 42)], radius=13, fill=(24, 26, 30, 145), outline=(255, 255, 255, 48), width=1)
    draw.text((PAD + 12, 20), brand_txt, font=bf_top, fill=(248, 245, 238))

    # 右上角精致胶囊（大神源仅保留探索造诣，避免与下方 5 格核心荣誉中的达成成就重复，让背景更通透）
    if is_dashen_src:
        res_pills: list[tuple[str, tuple[int, int, int]]] = []
        if xiuwei_explore > 0:
            res_pills.append((f"探索造诣 {xiuwei_explore:,}", (246, 222, 165)))
    else:
        res_pills = [
            (f"体力 {tili_val}/{tili_max}", (235, 201, 130)),
            (f"心力 {xinli_val}/{xinli_max}", (246, 222, 165)),
        ]
    rx_cursor = CARD_W - PAD
    rf_top = fonts.get(13, bold=True)
    for p_txt, p_col in res_pills:
        pw = int(_tw(p_txt, rf_top)) + 20
        draw.rounded_rectangle([(rx_cursor - pw, 16), (rx_cursor, 42)], radius=13, fill=(24, 26, 30, 155), outline=(229, 187, 106, 90), width=1)
        draw.text((rx_cursor - pw + 10, 20), p_txt, font=rf_top, fill=p_col)
        rx_cursor -= pw + 8

    # 左下角：玉金双描边头像 + 等级角标
    av_size = 92
    av_x, av_y = PAD, banner_h - av_size - 6
    draw.rounded_rectangle(
        [(av_x - 4, av_y - 4), (av_x + av_size + 4, av_y + av_size + 4)],
        radius=18,
        fill=(255, 255, 255, 245),
        outline=(*gold_line, 230),
        width=2,
    )
    av_im = imgs.get(avatar_url)
    if av_im is not None:
        surface.paste_fit(av_im, (av_x, av_y), (av_size, av_size), radius=14)
    else:
        draw.rounded_rectangle([(av_x, av_y), (av_x + av_size, av_y + av_size)], radius=14, fill=(140, 140, 148, 255))

    lv_text = f"Lv.{level}"
    lv_f = fonts.get(13, bold=True)
    lv_w = int(_tw(lv_text, lv_f)) + 14
    draw.rounded_rectangle(
        [(av_x + av_size - lv_w + 3, av_y + av_size - 21), (av_x + av_size + 3, av_y + av_size + 3)],
        radius=7,
        fill=(*ink_badge, 240),
        outline=(*gold_line, 210),
        width=1,
    )
    draw.text((av_x + av_size - lv_w + 10, av_y + av_size - 19), lv_text, font=lv_f, fill=TEXT_GOLD)

    # 角色大名（轻柔白描边保清晰度）+ ID/游历 + 标签胶囊
    nx = av_x + av_size + 18
    name_f = fonts.get(30, bold=True)
    for ox, oy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        draw.text((nx + ox, av_y + 4 + oy), role_name, font=name_f, fill=(255, 255, 255, 190))
    draw.text((nx, av_y + 4), role_name, font=name_f, fill=TEXT_DARK)

    meta_line = f"ID {role_id}" + (f"   ·   游历 {cr_day} 天" if cr_day else "")
    mf_id = fonts.get(15, bold=False)
    for ox, oy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        draw.text((nx + ox, av_y + 43 + oy), meta_line, font=mf_id, fill=(255, 255, 255, 165))
    draw.text((nx, av_y + 43), meta_line, font=mf_id, fill=TEXT_SUB)

    tags = [t for t in [school_name, club_name, f"风华 · {fashion_name}" if fashion_name else ""] if t]
    tx = nx
    ty = av_y + 67
    tf_tag = fonts.get(13, bold=True)
    for idx_t, t in enumerate(tags):
        tw_t = int(_tw(t, tf_tag)) + 18
        is_gold_tag = idx_t == len(tags) - 1 and fashion_name
        bg_c = (247, 240, 226, 245) if is_gold_tag else (255, 255, 255, 235)
        ol_c = (*gold_line, 220) if is_gold_tag else (*BORDER_LIGHT, 255)
        fg_c = TEXT_GOLD_DARK if is_gold_tag else TEXT_DARK
        draw.rounded_rectangle([(tx, ty), (tx + tw_t, ty + 24)], radius=12, fill=bg_c, outline=ol_c, width=1)
        draw.text((tx + 9, ty + 3), t, font=tf_tag, fill=fg_c)
        tx += tw_t + 8

    # 2. 核心荣誉卡片（大神源 5 格含达成成就，小程序源 4 格）
    y = banner_h + 12
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + stats_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
    explore_sub = f"探索造诣 {xiuwei_explore:,}" if xiuwei_explore > 0 else "八大区域合计"
    core_stats = [
        (f"{cur_goose:.3f}鹅", "武林造诣", f"最高 {max_goose:.3f}鹅" if max_goose > cur_goose else "当前备战", True),
        (f"{online_h}h", "游戏时长", f"已游历 {cr_day} 天" if cr_day else "累计在线", False),
        (f"{fashion_score:,}", "风华值", f"称号 · {fashion_name}" if fashion_name else "外观风华", False),
        (f"{total_explore:,}", "总探索度", explore_sub, False),
    ]
    if achievement_cnt > 0:
        core_stats.append((f"{achievement_cnt:,}", "达成成就", "江湖成就总数", False))

    n_stats = len(core_stats)
    stat_w = INNER_W / float(n_stats)
    val_font_size = 21 if n_stats >= 5 else 24
    for i, (val, label, sub, highlight) in enumerate(core_stats):
        cx = PAD + i * stat_w + stat_w / 2.0
        if i > 0:
            lx = PAD + i * stat_w
            draw.line([(lx, y + 20), (lx, y + stats_h - 20)], fill=(234, 229, 220, 255), width=1)
        vf = fonts.get(val_font_size, bold=True)
        lf = fonts.get(13, bold=True)
        sf = fonts.get(12, bold=False)
        draw.text((cx - _tw(label, lf) / 2, y + 14), label, font=lf, fill=TEXT_SUB)
        draw.text((cx - _tw(val, vf) / 2, y + 38), val, font=vf, fill=TEXT_GOLD_DARK if highlight else TEXT_DARK)
        draw.text((cx - _tw(sub, sf) / 2, y + 70), sub, font=sf, fill=TEXT_MUTED)

    # 3. 当前备战 · 双武学卡片（玉白大卡内嵌紧凑左右双卡）
    y += stats_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + kongfu_section_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
    draw_section_title(PAD + 16, y + 14, "当前备战 · 主副武学", f"造诣 {cur_goose:.3f}鹅")

    kf_card_y = y + 48
    kf_card_h = 96
    half_w = (INNER_W - 32 - 12) // 2
    for idx, (kf, lv, eq, slot_label) in enumerate(
        [(kf_main, kf_main_lv, eq_main, "主武学"), (kf_sub, kf_sub_lv, eq_sub, "副武学")]
    ):
        bx = PAD + 16 + idx * (half_w + 12)
        draw.rounded_rectangle([(bx, kf_card_y), (bx + half_w, kf_card_y + kf_card_h)], radius=11, fill=(*warm_tile, 255), outline=(232, 227, 218, 255), width=1)

        # 墨玉圆角武学图标框（衬托白色线稿图标）
        ik_size = 58
        ik_x, ik_y = bx + 12, kf_card_y + 19
        draw.rounded_rectangle([(ik_x, ik_y), (ik_x + ik_size, ik_y + ik_size)], radius=12, fill=(*ink_badge, 255), outline=(*gold_line, 180), width=1)
        kf_im = imgs.get(str(kf.get("pic_url") or ""))
        if kf_im is not None:
            surface.paste_resize(kf_im, (ik_x + 6, ik_y + 6), (46, 46))

        # 右侧武器展示框
        wp_size = 72
        wp_x, wp_y = bx + half_w - wp_size - 12, kf_card_y + 12
        draw.rounded_rectangle([(wp_x, wp_y), (wp_x + wp_size, wp_y + wp_size)], radius=10, fill=(255, 255, 255, 240), outline=(234, 228, 218, 255), width=1)
        eq_im = imgs.get(str(eq.get("long_icon_url") or "")) or imgs.get(str(eq.get("icon_url") or ""))
        if eq_im is not None:
            bbox = eq_im.getbbox()
            cropped_eq = eq_im.crop(bbox) if bbox else eq_im
            scale = min(58 / max(1, cropped_eq.width), 58 / max(1, cropped_eq.height))
            nw, nh = max(1, int(cropped_eq.width * scale)), max(1, int(cropped_eq.height * scale))
            surface.paste_resize(cropped_eq, (wp_x + (wp_size - nw) // 2, wp_y + (wp_size - nh) // 2), (nw, nh))
        else:
            ph = "佩兵"
            phf = fonts.get(13, bold=False)
            draw.text((wp_x + (wp_size - _tw(ph, phf)) / 2, wp_y + (wp_size - 16) / 2), ph, font=phf, fill=TEXT_MUTED)

        # 中间文字区
        tx_mid = ik_x + ik_size + 12
        mid_max_w = wp_x - tx_mid - 8
        kf_name = str(kf.get("name") or slot_label)
        liupai = str(kf.get("liupai_name") or "")
        draw.text((tx_mid, kf_card_y + 13), _trunc(kf_name, fonts.get(19, bold=True), mid_max_w), font=fonts.get(19, bold=True), fill=TEXT_DARK)
        sub_txt = f"{lv}级" + (f" · 流派 {liupai}" if liupai else "")
        draw.text((tx_mid, kf_card_y + 42), _trunc(sub_txt, fonts.get(13, bold=True), mid_max_w), font=fonts.get(13, bold=True), fill=TEXT_GOLD_DARK)
        eq_name = str(eq.get("name") or "")
        if eq_name:
            draw.text((tx_mid, kf_card_y + 65), _trunc(f"佩兵 · {eq_name}", fonts.get(13, bold=False), mid_max_w), font=fonts.get(13, bold=False), fill=TEXT_SUB)

    # 4. 心法（玉白大卡 + 4 格柔暖小卡 + 墨玉图标框）
    y += kongfu_section_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + xinfa_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
    draw_section_title(PAD + 16, y + 14, "装备心法", f"已装配 {len(xinfa_items)} / 4")

    xf_gap = 12
    xf_card_w = (INNER_W - 32 - xf_gap * 3) // 4
    xf_y = y + 48
    xf_h = xinfa_h - 64
    for idx, xf in enumerate(xinfa_items):
        xx = PAD + 16 + idx * (xf_card_w + xf_gap)
        draw.rounded_rectangle([(xx, xf_y), (xx + xf_card_w, xf_y + xf_h)], radius=11, fill=(*warm_tile, 255), outline=(232, 227, 218, 255), width=1)

        info = xf["info"]
        # 墨玉图标框
        ix_s = 56
        ix_x = xx + (xf_card_w - ix_s) // 2
        ix_y = xf_y + 11
        draw.rounded_rectangle([(ix_x, ix_y), (ix_x + ix_s, ix_y + ix_s)], radius=12, fill=(*ink_badge, 255), outline=(*gold_line, 180), width=1)
        x_im = imgs.get(str(info.get("icon_url") or ""))
        if x_im is not None:
            surface.paste_resize(x_im, (ix_x + 6, ix_y + 6), (44, 44))

        # 心法名
        xname = str(info.get("name") or f"心法{xf['id']}")
        nf = fonts.get(16, bold=True)
        ns = _trunc(xname, nf, xf_card_w - 14)
        draw.text((xx + (xf_card_w - _tw(ns, nf)) / 2, xf_y + 73), ns, font=nf, fill=TEXT_DARK)

        # 类型胶囊 + 6 颗重数点
        tname = str(info.get("type_name") or "通用")
        tf = fonts.get(12, bold=True)
        tw_p = int(_tw(tname, tf)) + 14
        px = xx + (xf_card_w - tw_p) // 2
        draw.rounded_rectangle([(px, xf_y + 98), (px + tw_p, xf_y + 116)], radius=9, fill=(244, 236, 222, 255))
        draw.text((px + 7, xf_y + 99), tname, font=tf, fill=TEXT_GOLD_DARK)

        rank = xf["rank"]
        dot_r = 3
        dot_gap = 12
        start_dx = xx + (xf_card_w - (6 * dot_gap - 6)) // 2
        for d in range(6):
            dc = TEXT_GOLD_DARK if d < rank else (212, 207, 198)
            cx = start_dx + d * dot_gap
            cy = xf_y + 127
            draw.ellipse([(cx - dot_r, cy - dot_r), (cx + dot_r, cy + dot_r)], fill=dc)

    # 5. 奇术（玉白大卡 + 2 行 × 4 列柔暖小卡 + 墨玉图标框）
    y += xinfa_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + qishu_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
    equipped_qs = sum(1 for q in qishu_items if q["id"])
    draw_section_title(PAD + 16, y + 14, "奇术装配", f"已装配 {equipped_qs} / 8")

    qs_gap_x = 10
    qs_gap_y = 10
    qs_w = (INNER_W - 32 - qs_gap_x * 3) // 4
    qs_h = 70
    qs_start_y = y + 48
    for idx, qs in enumerate(qishu_items):
        r, c = idx // 4, idx % 4
        qx = PAD + 16 + c * (qs_w + qs_gap_x)
        qy = qs_start_y + r * (qs_h + qs_gap_y)
        draw.rounded_rectangle([(qx, qy), (qx + qs_w, qy + qs_h)], radius=10, fill=(*warm_tile, 255), outline=(232, 227, 218, 255), width=1)

        info = qs["info"]
        iq_s = 46
        iq_x, iq_y = qx + 10, qy + 12
        draw.rounded_rectangle([(iq_x, iq_y), (iq_x + iq_s, iq_y + iq_s)], radius=9, fill=(*ink_badge, 255), outline=(*gold_line, 160), width=1)
        q_im = imgs.get(str(info.get("pic_url") or ""))
        if q_im is not None:
            surface.paste_fit(q_im, (iq_x + 4, iq_y + 4), (38, 38), radius=6)

        qname = str(info.get("name") or (f"奇术{qs['id']}" if qs["id"] else "空槽"))
        draw.text((qx + 64, qy + 13), _trunc(qname, fonts.get(15, bold=True), qs_w - 72), font=fonts.get(15, bold=True), fill=TEXT_DARK)
        lv_s = f"{qs['level']}重" if qs["level"] else "未装配"
        lf_q = fonts.get(12, bold=True)
        lw_q = int(_tw(lv_s, lf_q)) + 12
        draw.rounded_rectangle([(qx + 64, qy + 39), (qx + 64 + lw_q, qy + 57)], radius=7, fill=(244, 236, 222, 255))
        draw.text((qx + 70, qy + 40), lv_s, font=lf_q, fill=TEXT_GOLD_DARK)

    # 6. 八大区域探索度（带细金占比进度条，无重复）
    y += qishu_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + region_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
    draw_section_title(PAD + 16, y + 14, "江湖探索 · 八大区域", f"总计 {total_explore:,}")

    reg_gap = 10
    reg_w = (INNER_W - 32 - reg_gap * 3) // 4
    reg_h = 54
    for idx, (sname, val) in enumerate(region_list):
        r, c = idx // 4, idx % 4
        rx = PAD + 16 + c * (reg_w + reg_gap)
        ry = y + 48 + r * (reg_h + 10)
        draw.rounded_rectangle([(rx, ry), (rx + reg_w, ry + reg_h)], radius=10, fill=(*warm_tile, 255), outline=(232, 227, 218, 255), width=1)
        draw.text((rx + 12, ry + 10), sname, font=fonts.get(14, bold=True), fill=TEXT_SUB)
        vs = str(val)
        vf = fonts.get(17, bold=True)
        draw.text((rx + reg_w - _tw(vs, vf) - 12, ry + 8), vs, font=vf, fill=TEXT_DARK)

        # 底部精致细金相对占比条
        bar_x1, bar_x2 = rx + 12, rx + reg_w - 12
        bar_y = ry + 39
        draw.rounded_rectangle([(bar_x1, bar_y), (bar_x2, bar_y + 5)], radius=3, fill=(232, 226, 216, 255))
        pct = min(1.0, max(0.06, val / max(1, max_explore)))
        fill_x2 = bar_x1 + max(8, int((bar_x2 - bar_x1) * pct))
        draw.rounded_rectangle([(bar_x1, bar_y), (fill_x2, bar_y + 5)], radius=3, fill=(*gold_line, 255))

    # 7. 页脚
    y += region_h + 14
    ts_str = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M") if fetched_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · 角色名片 · 同步于 {ts_str}（官方数据约 1 小时延迟，本地缓存 30 分钟）"
    ff = fonts.get(13, bold=False)
    draw.text(((CARD_W - _tw(foot, ff)) / 2, y + 6), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path


async def render_equip_attr_card(data: dict[str, Any], qq_id: int, fetched_at: float, force: bool = False) -> Path:
    """绘制完整战斗属性 + 8 件装备（调律/定音/套装/强化）长图"""
    ensure_dirs()
    out_path = RENDERS_DIR / f"equip_{qq_id}.png"
    cache_key = f"{RENDER_CACHE_VER}|equip_v2|{qq_id}|{fetched_at:.3f}" if fetched_at > 0 else ""
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    await game_configs.ensure_fresh()

    role_name = str(data.get("roleName") or "无名游侠")
    goose = int(data.get("xiuWeiKungFu") or 0) / 10000.0
    five = data.get("fiveDimVo") or {}
    attr = data.get("xiuWeiAttrV2Vo") or {}
    dmg = data.get("damageIncreaseVo") or {}

    slot_lv_map = {str(pair[0]): int(pair[1]) for pair in (data.get("slot2lv") or []) if len(pair) >= 2}
    wear_detail = data.get("wearEquipsDetailed") or {}

    # 仅展示与统计 8 件主战斗装备（不含槽位 9 玦、槽位 21 弓箭）：
    # 第1行 主武器/副武器，第2行 环/佩，第3行 冠/甲，第4行 胫甲/腕甲
    equip_order = ["1", "2", "10", "11", "3", "4", "5", "8"]
    equip_cards_data: list[dict[str, Any]] = []
    urls: set[str] = set()
    av_url = game_configs.get_avatar_url(data.get("roleAvatar"))
    if av_url:
        urls.add(av_url)

    # 统计 8 件主装备的调律与定音词条个数
    summary_acc: dict[tuple[bool, str], dict[str, Any]] = {}
    tiaolv_total = 0
    tiaolv_gold = 0
    dingyin_total = 0
    ratio_sum = 0.0
    ratio_cnt = 0

    for slot in equip_order:
        det = wear_detail.get(slot)
        if not det:
            continue
        eq_id = str(det.get("no") or "")
        ex = det.get("exVo") or {}
        eq_info = game_configs.get_equip(eq_id)
        suit_info = game_configs.get_suit(ex.get("suffix"))
        icon_url = str(eq_info.get("icon_url") or "")
        if icon_url:
            urls.add(icon_url)

        affixes: list[dict[str, Any]] = []
        tone_dy_id = str(ex.get("toneDeterMin") or "")
        for af in ex.get("baseAffixes") or []:
            arr = af.get("equipmentDetails") or []
            if len(arr) >= 4:
                aid, aval, ratio, quality = arr[0], float(arr[1]), float(arr[2]), int(arr[3])
                is_tone_dy = bool(tone_dy_id) and str(aid) == tone_dy_id
                desc, val_s, is_dy = game_configs.format_affix(aid, aval, force_dingyin=is_tone_dy)
                affixes.append(
                    {
                        "desc": desc,
                        "val": val_s,
                        "ratio": int(round(ratio * 100)),
                        "quality": quality,
                        "is_dingyin": is_dy,
                    }
                )
                key = (is_dy, desc)
                if key not in summary_acc:
                    summary_acc[key] = {
                        "aid": aid,
                        "desc": desc,
                        "is_dingyin": is_dy,
                        "val_sum": 0.0,
                        "count": 0,
                        "gold_count": 0,
                        "ratio_sum": 0.0,
                    }
                entry = summary_acc[key]
                entry["val_sum"] += aval
                entry["count"] += 1
                entry["ratio_sum"] += ratio * 100.0
                if quality >= 3:
                    entry["gold_count"] += 1
                if is_dy:
                    dingyin_total += 1
                else:
                    tiaolv_total += 1
                    if quality >= 3:
                        tiaolv_gold += 1
                ratio_sum += ratio * 100.0
                ratio_cnt += 1

        equip_cards_data.append(
            {
                "slot": slot,
                "slot_name": EQUIP_SLOT_NAMES.get(slot, f"槽位{slot}"),
                "name": str(eq_info.get("name") or f"装备#{eq_id}"),
                "icon_url": icon_url,
                "suit": str(suit_info.get("name") or ""),
                "enhance": slot_lv_map.get(slot, 0),
                "affixes": affixes,
            }
        )

    # 整理 8 件装备累计词条（调律区 + 定音区）
    tiaolv_summary: list[dict[str, Any]] = []
    dingyin_summary: list[dict[str, Any]] = []
    for item in summary_acc.values():
        _, formatted_sum, _ = game_configs.format_affix(item["aid"], item["val_sum"])
        row = {
            "desc": item["desc"],
            "val_str": f"+{formatted_sum}",
            "count": item["count"],
            "gold_count": item["gold_count"],
            "avg_ratio": int(round(item["ratio_sum"] / max(1, item["count"]))),
            "is_dingyin": item["is_dingyin"],
        }
        if item["is_dingyin"]:
            dingyin_summary.append(row)
        else:
            tiaolv_summary.append(row)

    tiaolv_summary.sort(key=lambda x: (-x["count"], -x["gold_count"], x["desc"]))
    dingyin_summary.sort(key=lambda x: (-x["count"], x["desc"]))
    avg_ratio_all = ratio_sum / ratio_cnt if ratio_cnt else 0.0

    imgs = await _fetch_cached_images(urls)

    # 属性列表数据
    combat_rows = [
        ("最大气血", _fmt_num(attr.get("hpMax"), 0)),
        ("外功攻击", f"{_fmt_num(attr.get('minWAtk'), 0)} ~ {_fmt_num(attr.get('maxWAtK'), 0)}"),
        ("外功防御", _fmt_num(attr.get("wdef"), 1)),
        ("精准率", _fmt_pct(attr.get("acr"))),
        ("会心率 / 直接会心", f"{_fmt_pct(attr.get('cri'))} / {_fmt_pct(attr.get('directCriProb'))}"),
        ("会意率 / 直接会意", f"{_fmt_pct(attr.get('bash'))} / {_fmt_pct(attr.get('directBashProb'))}"),
        ("外功穿透 / 属性穿透", f"{_fmt_num(dmg.get('wAtkPen'), 1)} / {_fmt_num(dmg.get('proPenShow'), 1)}"),
        ("生效属性攻", f"{_fmt_num(attr.get('minActiveProAtk'), 1)} ~ {_fmt_num(attr.get('maxActiveProAtk'), 1)}"),
        ("全伤 / 首领增伤", f"{_fmt_pct(dmg.get('allDamageScale'))} / {_fmt_pct(dmg.get('bossTargetDmgUp'))}"),
        ("特定武器增伤", _fmt_pct(dmg.get("specificWeaponEffectUpShow"))),
    ]

    # 计算 8 件装备词条统计卡片高度（调律 3 列、定音 2 列）
    tl_cols = 3
    tl_rows = (len(tiaolv_summary) + tl_cols - 1) // tl_cols
    dy_rows = (len(dingyin_summary) + 1) // 2
    sum_row_h = 40
    summary_box_h = 54 + tl_rows * sum_row_h + (10 + dy_rows * 38 if dy_rows > 0 else 0) + 12
    if tl_rows == 0 and dy_rows == 0:
        summary_box_h = 88

    # 计算装备区行高（2 列网格）
    rows_count = (len(equip_cards_data) + 1) // 2
    eq_card_h = 224
    header_h = 84
    attr_box_h = 286
    grid_h = rows_count * (eq_card_h + 12)
    total_h = PAD + header_h + 14 + attr_box_h + 14 + summary_box_h + 16 + 34 + grid_h + 44

    surface = _HiDPICanvas(CARD_W, total_h, (*BG_PAPER, 255))
    draw = surface.draw

    # 顶部标题条
    y = PAD
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
    av_im = imgs.get(av_url)
    if av_im is not None:
        surface.paste_fit(av_im, (PAD + 16, y + 14), (56, 56), radius=10)
    draw.text((PAD + 86, y + 14), f"{role_name} · 战斗属性与完整装备", font=fonts.get(23, bold=True), fill=TEXT_WHITE)
    draw.text((PAD + 86, y + 48), f"当前武林造诣：{goose:.3f}鹅", font=fonts.get(16, bold=False), fill=TEXT_GOLD)

    # 战斗属性与五维卡片
    y += header_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + attr_box_h)], radius=12, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
    draw.text((PAD + 16, y + 12), "五维与战斗属性面板", font=fonts.get(19, bold=True), fill=TEXT_DARK)
    if dmg.get("_estimated"):
        est_s = "穿透/增伤由120阶装备精准推算"
        ef = fonts.get(12, bold=True)
        ew = int(_tw(est_s, ef)) + 16
        draw.rounded_rectangle([(CARD_W - PAD - 16 - ew, y + 13), (CARD_W - PAD - 16, y + 35)], radius=11, fill=(246, 241, 232, 255))
        draw.text((CARD_W - PAD - 16 - ew + 8, y + 16), est_s, font=ef, fill=TEXT_GOLD_DARK)

    # 五维横条（严格对齐官网 equip_prop.txt：CON=体、AGI=御、CRI=敏、BAS=势、STR=劲）
    dims = [
        ("体", five.get("con")),
        ("御", five.get("agi")),
        ("敏", five.get("cri")),
        ("势", five.get("bas")),
        ("劲", five.get("str")),
    ]
    dim_w = (INNER_W - 32 - 40) // 5
    for idx, (dn, dv) in enumerate(dims):
        dx = PAD + 16 + idx * (dim_w + 10)
        dy = y + 46
        draw.rounded_rectangle([(dx, dy), (dx + dim_w, dy + 42)], radius=8, fill=(*BG_SUB, 255))
        draw.text((dx + 12, dy + 9), f"{dn}  {_fmt_num(dv, 1)}", font=fonts.get(16, bold=True), fill=TEXT_DARK)

    # 10 项核心属性（2 列 × 5 行）
    attr_col_w = (INNER_W - 48) // 2
    for idx, (aname, aval) in enumerate(combat_rows):
        r, c = idx // 2, idx % 2
        ax = PAD + 16 + c * (attr_col_w + 16)
        ay = y + 102 + r * 34
        draw.text((ax, ay), aname, font=fonts.get(16, bold=False), fill=TEXT_SUB)
        vf = fonts.get(16, bold=True)
        draw.text((ax + attr_col_w - _tw(aval, vf), ay), aval, font=vf, fill=TEXT_DARK)
        draw.line([(ax, ay + 27), (ax + attr_col_w, ay + 27)], fill=(238, 236, 231, 255), width=1)

    # 8 件主装备词条个数统计卡片（不含弓、玦）
    y += attr_box_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + summary_box_h)], radius=12, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
    draw.text((PAD + 16, y + 13), "8件装备词条统计", font=fonts.get(19, bold=True), fill=TEXT_DARK)

    meta_s = f"调律 {tiaolv_total}条(金{tiaolv_gold}) · 定音 {dingyin_total}条 · 均满度 {avg_ratio_all:.1f}%"
    mf = fonts.get(13, bold=True)
    mw = int(_tw(meta_s, mf)) + 18
    draw.rounded_rectangle([(CARD_W - PAD - 16 - mw, y + 13), (CARD_W - PAD - 16, y + 37)], radius=12, fill=(*BG_SUB, 255))
    draw.text((CARD_W - PAD - 16 - mw + 9, y + 16), meta_s, font=mf, fill=TEXT_GOLD_DARK)

    sy = y + 52
    if not tiaolv_summary and not dingyin_summary:
        draw.text((PAD + 16, sy), "暂无可统计的装备词条数据", font=fonts.get(15, bold=False), fill=TEXT_MUTED)
    else:
        tl_gap = 10
        tl_col_w = (INNER_W - 32 - tl_gap * (tl_cols - 1)) // tl_cols
        for idx, item in enumerate(tiaolv_summary):
            r, c = idx // tl_cols, idx % tl_cols
            sx = PAD + 16 + c * (tl_col_w + tl_gap)
            ry = sy + r * sum_row_h
            draw.rounded_rectangle([(sx, ry), (sx + tl_col_w, ry + 32)], radius=8, fill=(*BG_SUB, 255))
            cnt_s = f"{item['count']}条"
            cf = fonts.get(15, bold=True)
            cnt_w = _tw(cnt_s, cf)
            nf = fonts.get(14, bold=False)
            name_s = _trunc(item["desc"], nf, int(tl_col_w - cnt_w - 24))
            cnt_color = TEXT_GOLD_DARK if item["gold_count"] > 0 else TEXT_DARK
            draw.text((sx + 10, ry + 7), name_s, font=nf, fill=TEXT_DARK)
            draw.text((sx + tl_col_w - cnt_w - 10, ry + 6), cnt_s, font=cf, fill=cnt_color)

        if dingyin_summary:
            dy_start = sy + tl_rows * sum_row_h + 8
            dy_col_w = (INNER_W - 48) // 2
            for idx, item in enumerate(dingyin_summary):
                r, c = idx // 2, idx % 2
                sx = PAD + 16 + c * (dy_col_w + 16)
                ry = dy_start + r * 38
                draw.rounded_rectangle([(sx, ry), (sx + dy_col_w, ry + 32)], radius=8, fill=(238, 245, 252, 255))
                cnt_s = f"{item['count']}条"
                cf = fonts.get(15, bold=True)
                cnt_w = _tw(cnt_s, cf)
                left_label = f"[定音] {item['desc']}"
                lf = fonts.get(14, bold=True)
                draw.text((sx + 10, ry + 7), _trunc(left_label, lf, int(dy_col_w - cnt_w - 24)), font=lf, fill=TEXT_BLUE)
                draw.text((sx + dy_col_w - cnt_w - 10, ry + 6), cnt_s, font=cf, fill=TEXT_BLUE)

    # 装备详情双列卡片
    y += summary_box_h + 16
    draw.text((PAD, y), f"穿戴装备调律与定音明细（共{len(equip_cards_data)}件）", font=fonts.get(20, bold=True), fill=TEXT_DARK)
    y += 34

    eq_w = (INNER_W - 14) // 2
    for idx, eq in enumerate(equip_cards_data):
        r, c = idx // 2, idx % 2
        ex = PAD + c * (eq_w + 14)
        ey = y + r * (eq_card_h + 12)
        draw.rounded_rectangle([(ex, ey), (ex + eq_w, ey + eq_card_h)], radius=12, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)

        im = imgs.get(eq["icon_url"])
        if im is not None:
            surface.paste_fit(im, (ex + 12, ey + 12), (46, 46), radius=8)

        title = f"[{eq['slot_name']}] {eq['name']}"
        draw.text((ex + 66, ey + 12), _trunc(title, fonts.get(17, bold=True), eq_w - 78), font=fonts.get(17, bold=True), fill=TEXT_DARK)
        sub_parts = []
        if eq["suit"]:
            sub_parts.append(f"套装：{eq['suit']}")
        if eq["enhance"]:
            sub_parts.append(f"叠音 +{eq['enhance']}")
        draw.text((ex + 66, ey + 38), "  ·  ".join(sub_parts) or "无套装", font=fonts.get(14, bold=False), fill=TEXT_GOLD_DARK)

        draw.line([(ex + 12, ey + 66), (ex + eq_w - 12, ey + 66)], fill=(238, 236, 231, 255), width=1)

        af_y = ey + 74
        for af in eq["affixes"][:6]:
            prefix = "[定音] " if af["is_dingyin"] else ""
            color = TEXT_BLUE if af["is_dingyin"] else (TEXT_GOLD_DARK if af["quality"] >= 3 else TEXT_SUB)
            left_s = _trunc(f"{prefix}{af['desc']}", fonts.get(14, bold=af["is_dingyin"]), eq_w - 115)
            right_s = f"+{af['val']} ({af['ratio']}%)"
            draw.text((ex + 12, af_y), left_s, font=fonts.get(14, bold=af["is_dingyin"]), fill=color)
            rf = fonts.get(14, bold=True)
            draw.text((ex + eq_w - _tw(right_s, rf) - 12, af_y), right_s, font=rf, fill=color)
            af_y += 23

    ts_str = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M") if fetched_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · 装备与战斗属性 · 同步于 {ts_str}"
    ff = fonts.get(14, bold=False)
    draw.text(((CARD_W - _tw(foot, ff)) / 2, total_h - 32), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path


def _region_level_badge(score: int) -> tuple[str, tuple[int, int, int]]:
    """根据探索度估算区域声望等级与称号（匹配官方小程序档位风格）"""
    if score >= 12000:
        return "6级 · 名震一方", (184, 134, 42)
    if score >= 7500:
        return "5级 · 威名远扬", (176, 126, 48)
    if score >= 4500:
        return "4级 · 小有名气", (148, 86, 82)
    if score >= 2500:
        return "3级 · 声名鹊起", (86, 126, 152)
    if score >= 1000:
        return "2级 · 略有薄名", (102, 132, 102)
    return "1级 · 初出茅庐", (130, 134, 142)


async def render_explore_card(
    role_data: dict[str, Any],
    explore_data: dict[str, Any] | None,
    qq_id: int,
    fetched_at: float,
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》八大区域斜切官方风景总探索长图（自动适配网易大神与小程序数据源）"""
    ensure_dirs()
    out_path = RENDERS_DIR / f"explore_{qq_id}.png"
    is_ds_mode = (role_data.get("_source") == "dashen") or (explore_data is None)
    cache_key = f"{RENDER_CACHE_VER}|explore|{'ds' if is_ds_mode else 'mini'}|{qq_id}|{fetched_at:.3f}" if fetched_at > 0 else ""
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    await game_configs.ensure_fresh()

    role_name = str(role_data.get("roleName") or "无名游侠")
    avatar_url = game_configs.get_avatar_url(role_data.get("roleAvatar"))
    imgs = await _fetch_cached_images({avatar_url} if avatar_url else set())

    # ---------- 网易大神模式：聚焦总探索造诣、八域探索分、宝箱与蹊跷（绝不画无数据的猫戏/妙妙喵/空武林录） ----------
    if is_ds_mode:
        chest_map: dict[str, int] = {}
        for item in role_data.get("chestByRegion") or []:
            if isinstance(item, dict) and item.get("region") is not None:
                chest_map[str(item["region"])] = int(item.get("count") or 0)
        qiqiao_map: dict[str, int] = {}
        for item in role_data.get("qiQiaoByRegion") or []:
            if isinstance(item, dict) and item.get("region") is not None:
                qiqiao_map[str(item["region"])] = int(item.get("count") or 0)

        ds_cards: list[dict[str, Any]] = []
        tot_score = 0
        tot_box = 0
        tot_qq = 0
        for skey, fr_id, name, accent in REGION_DETAIL_META:
            reg_code = skey.replace("scores", "")
            sc = int(role_data.get(skey) or 0)
            has_box = reg_code in chest_map
            has_qq = reg_code in qiqiao_map
            box_v = chest_map.get(reg_code, 0)
            qq_v = qiqiao_map.get(reg_code, 0)
            tot_score += sc
            tot_box += box_v
            tot_qq += qq_v
            badge_txt, _ = _region_level_badge(sc)
            ds_cards.append(
                {
                    "fr_id": fr_id,
                    "name": name,
                    "score": sc,
                    "accent": accent,
                    "badge_text": badge_txt,
                    "has_box": has_box,
                    "box": box_v,
                    "has_qq": has_qq,
                    "qiqiao": qq_v,
                }
            )

        max_sc = max((c["score"] for c in ds_cards), default=1) or 1
        xiuwei_explore = int(role_data.get("xiuweiExplore") or 0)

        paper_bg = (242, 239, 233)
        header_h = 86
        summary_h = 90
        card_h = 128
        card_gap = 12
        list_h = len(ds_cards) * card_h + (len(ds_cards) - 1) * card_gap
        total_h = PAD + header_h + 14 + summary_h + 16 + 32 + list_h + 48

        surface = _HiDPICanvas(CARD_W, total_h, (*paper_bg, 255))
        draw = surface.draw

        # 1. 顶部墨金标题栏
        y = PAD
        draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
        av_im = imgs.get(avatar_url)
        if av_im is not None:
            surface.paste_fit(av_im, (PAD + 16, y + 15), (56, 56), radius=10)
        draw.text((PAD + 86, y + 15), f"{role_name} · 江湖探索总览", font=fonts.get(23, bold=True), fill=TEXT_WHITE)
        draw.text((PAD + 86, y + 50), "八大区域风景总览 · 探索造诣与宝箱蹊跷统计", font=fonts.get(15, bold=False), fill=(185, 189, 198))

        tot_lbl = f"总探索度 {tot_score:,}"
        tf = fonts.get(17, bold=True)
        tw_tot = int(_tw(tot_lbl, tf)) + 24
        draw.rounded_rectangle(
            [(CARD_W - PAD - 16 - tw_tot, y + 25), (CARD_W - PAD - 16, y + 61)],
            radius=18,
            fill=(54, 58, 66, 255),
            outline=(212, 178, 110, 170),
            width=1,
        )
        draw.text((CARD_W - PAD - 16 - tw_tot + 12, y + 32), tot_lbl, font=tf, fill=TEXT_GOLD)

        # 2. 全图四项核心汇总（真实有效字段，无空项）
        y += header_h + 14
        draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + summary_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
        top4 = [
            ("探索造诣", f"{xiuwei_explore:,}" if xiuwei_explore > 0 else "--", "全图游历造诣"),
            ("八域总探索分", f"{tot_score:,}", "八大区域合计"),
            ("累计宝箱", f"{tot_box:,}", "已统计大区合计"),
            ("累计蹊跷", f"{tot_qq:,}", "见闻奇物采集"),
        ]
        col4 = INNER_W // 4
        for idx, (lbl, val, sub) in enumerate(top4):
            cx = PAD + idx * col4 + col4 // 2
            if idx > 0:
                lx = PAD + idx * col4
                draw.line([(lx, y + 18), (lx, y + summary_h - 18)], fill=(234, 229, 220, 255), width=1)
            lf = fonts.get(13, bold=True)
            vf = fonts.get(23, bold=True)
            sf = fonts.get(12, bold=False)
            draw.text((cx - _tw(lbl, lf) / 2, y + 12), lbl, font=lf, fill=TEXT_SUB)
            draw.text((cx - _tw(val, vf) / 2, y + 34), val, font=vf, fill=TEXT_GOLD_DARK if idx == 0 else TEXT_DARK)
            draw.text((cx - _tw(sub, sf) / 2, y + 65), sub, font=sf, fill=TEXT_MUTED)

        # 3. 八大区域斜切风景大卡
        y += summary_h + 16
        draw.rounded_rectangle([(PAD, y + 3), (PAD + 4, y + 22)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
        draw.text((PAD + 12, y), "八大区域探索明细", font=fonts.get(19, bold=True), fill=TEXT_DARK)
        y += 32

        for rc in ds_cards:
            cx1, cy1 = PAD, y
            cx2, cy2 = CARD_W - PAD, y + card_h
            draw.rounded_rectangle([(cx1, cy1), (cx2, cy2)], radius=13, fill=(252, 250, 247, 255), outline=(222, 217, 208, 255), width=1)

            bg_x1 = cx1 + 372
            bg_img = _load_region_bg(rc["fr_id"])
            _paste_slanted_region_bg(
                surface,
                bg_img,
                bg_x1,
                cy1 + 1,
                cx2 - 1,
                cy2 - 1,
                slant=48,
                radius_tr=12,
                fallback_rgb=rc["accent"],
            )

            # 右上角等级称号浮标
            bf = fonts.get(17, bold=True)
            btxt = rc["badge_text"]
            bw = _tw(btxt, bf)
            bx = cx2 - 16 - bw
            by = cy1 + 14
            draw.text((bx + 1, by + 1), btxt, font=bf, fill=(20, 20, 24, 180))
            draw.text((bx, by), btxt, font=bf, fill=TEXT_WHITE)

            # 左侧内容：区域名 + 探索分 + 进度条 + 宝箱/蹊跷
            draw.text((cx1 + 20, cy1 + 14), rc["name"], font=fonts.get(23, bold=True), fill=TEXT_DARK)
            bar_x1 = cx1 + 20
            bar_x2 = bg_x1 - 10
            draw.text((bar_x1, cy1 + 52), "探索度", font=fonts.get(14, bold=False), fill=TEXT_SUB)
            sc_txt = f"{rc['score']:,}"
            sc_font = fonts.get(18, bold=True)
            is_gold_bar = rc["score"] >= 9000
            bar_color = (182, 142, 72) if is_gold_bar else (42, 42, 44)
            draw.text((bar_x2 - _tw(sc_txt, sc_font), cy1 + 48), sc_txt, font=sc_font, fill=(166, 122, 48) if is_gold_bar else TEXT_DARK)

            bar_y = cy1 + 75
            draw.rounded_rectangle([(bar_x1, bar_y), (bar_x2, bar_y + 6)], radius=3, fill=(228, 224, 216, 255))
            ratio = min(1.0, max(0.06, rc["score"] / max(9000.0, float(max_sc))))
            fill_w = max(12, int((bar_x2 - bar_x1) * ratio))
            draw.rounded_rectangle([(bar_x1, bar_y), (bar_x1 + fill_w, bar_y + 6)], radius=3, fill=(*bar_color, 255))

            # 底部宝箱 / 蹊跷统计（有采集数据的区域显示紧凑徽章，无采集数据的区域优雅展示说明）
            if rc["has_box"] or rc["has_qq"]:
                cur_x = bar_x1
                cf_lbl = fonts.get(13, bold=False)
                cf_val = fonts.get(15, bold=True)
                pairs: list[tuple[str, int]] = []
                if rc["has_box"]:
                    pairs.append(("宝箱", rc["box"]))
                if rc["has_qq"]:
                    pairs.append(("蹊跷", rc["qiqiao"]))
                for pi, (plbl, pval) in enumerate(pairs):
                    if pi > 0:
                        draw.text((cur_x, cy1 + 95), "·", font=cf_lbl, fill=(186, 180, 170))
                        cur_x += 14
                    draw.text((cur_x, cy1 + 95), plbl, font=cf_lbl, fill=TEXT_SUB)
                    cur_x += int(_tw(plbl, cf_lbl)) + 5
                    vs = f"{pval:,}"
                    draw.text((cur_x, cy1 + 93), vs, font=cf_val, fill=TEXT_DARK)
                    cur_x += int(_tw(vs, cf_val)) + 14
            else:
                draw.text((bar_x1, cy1 + 95), "大神暂未开放该区域宝箱/蹊跷细分统计", font=fonts.get(12, bold=False), fill=TEXT_MUTED)

            draw.rounded_rectangle([(cx1, cy1), (cx2, cy2)], radius=13, outline=(220, 214, 204, 255), width=1)
            y += card_h + card_gap

        ts_str = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M") if fetched_at else datetime.now().strftime("%Y-%m-%d %H:%M")
        foot = f"燕云小助手 · 区域探索总览（网易大神） · 同步于 {ts_str}"
        ff = fonts.get(13, bold=False)
        draw.text(((CARD_W - _tw(foot, ff)) / 2, total_h - 32), foot, font=ff, fill=TEXT_MUTED)

        surface.save_png(out_path)
        _render_cache.put(out_path, cache_key)
        return out_path

    region_cards, totals = _build_explore_regions(role_data, explore_data)

    paper_bg = (242, 239, 233)
    strip_bg = (248, 245, 239)
    header_h = 86
    summary_h = 90
    card_top_h = 126
    card_bot_h = 54
    card_h = card_top_h + card_bot_h
    card_gap = 14
    list_h = len(region_cards) * card_h + (len(region_cards) - 1) * card_gap
    total_h = PAD + header_h + 14 + summary_h + 16 + 32 + list_h + 48

    surface = _HiDPICanvas(CARD_W, total_h, (*paper_bg, 255))
    draw = surface.draw

    # 1. 顶部墨金标题栏
    y = PAD
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
    av_im = imgs.get(avatar_url)
    if av_im is not None:
        surface.paste_fit(av_im, (PAD + 16, y + 15), (56, 56), radius=10)
    draw.text((PAD + 86, y + 15), f"{role_name} · 江湖探索总览", font=fonts.get(23, bold=True), fill=TEXT_WHITE)
    draw.text((PAD + 86, y + 50), "八大区域风景总览 · 众生游历与武林录明细", font=fonts.get(15, bold=False), fill=(185, 189, 198))

    tot_lbl = f"总探索度 {totals['score']:,}"
    tf = fonts.get(17, bold=True)
    tw_tot = int(_tw(tot_lbl, tf)) + 24
    draw.rounded_rectangle(
        [(CARD_W - PAD - 16 - tw_tot, y + 25), (CARD_W - PAD - 16, y + 61)],
        radius=18,
        fill=(54, 58, 66, 255),
        outline=(212, 178, 110, 170),
        width=1,
    )
    draw.text((CARD_W - PAD - 16 - tw_tot + 12, y + 32), tot_lbl, font=tf, fill=TEXT_GOLD)

    # 2. 全图四项采集总汇总卡片
    y += header_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + summary_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
    top4 = [
        ("累计宝箱", f"{totals['box']:,}", "含奇珍与密藏"),
        ("累计蹊跷", f"{totals['qiqiao']:,}", "见闻奇物采集"),
        ("累计猫戏", f"{totals['cat']:,}", "江湖撸猫记录"),
        ("累计妙妙喵", f"{totals['miao']:,}", "试炼与风物"),
    ]
    col4 = INNER_W // 4
    for idx, (lbl, val, sub) in enumerate(top4):
        cx = PAD + idx * col4 + col4 // 2
        if idx > 0:
            lx = PAD + idx * col4
            draw.line([(lx, y + 18), (lx, y + summary_h - 18)], fill=(234, 229, 220, 255), width=1)
        lf = fonts.get(13, bold=True)
        vf = fonts.get(23, bold=True)
        sf = fonts.get(12, bold=False)
        draw.text((cx - _tw(lbl, lf) / 2, y + 12), lbl, font=lf, fill=TEXT_SUB)
        draw.text((cx - _tw(val, vf) / 2, y + 34), val, font=vf, fill=TEXT_GOLD_DARK if idx == 0 else TEXT_DARK)
        draw.text((cx - _tw(sub, sf) / 2, y + 65), sub, font=sf, fill=TEXT_MUTED)

    # 3. 八大区域横版斜切官方风景大卡片
    y += summary_h + 16
    draw.rounded_rectangle([(PAD, y + 3), (PAD + 4, y + 22)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    draw.text((PAD + 12, y), "八大区域探索明细", font=fonts.get(19, bold=True), fill=TEXT_DARK)
    y += 32

    for rc in region_cards:
        cx1, cy1 = PAD, y
        cx2, cy2 = CARD_W - PAD, y + card_h
        split_y = cy1 + card_top_h

        # 主卡片底色（宣纸白）
        draw.rounded_rectangle([(cx1, cy1), (cx2, cy2)], radius=13, fill=(252, 250, 247, 255), outline=(222, 217, 208, 255), width=1)

        # 下半条武林录明细底色（圆角仅底部）
        draw.rounded_rectangle([(cx1 + 1, split_y - 10), (cx2 - 1, cy2 - 1)], radius=12, fill=(*strip_bg, 255))
        draw.rectangle([(cx1 + 1, split_y - 10), (cx2 - 1, split_y)], fill=(252, 250, 247, 255))

        # 右半边官方斜切风景图
        bg_x1 = cx1 + 372
        bg_img = _load_region_bg(rc["fr_id"])
        _paste_slanted_region_bg(
            surface,
            bg_img,
            bg_x1,
            cy1 + 1,
            cx2 - 1,
            split_y,
            slant=48,
            radius_tr=12,
            fallback_rgb=rc["accent"],
        )

        # 右上角称号文字（模仿小程序右上角「6级·名震一方」白色浮标 + 轻微投影）
        bf = fonts.get(17, bold=True)
        btxt = rc["badge_text"]
        bw = _tw(btxt, bf)
        bx = cx2 - 16 - bw
        by = cy1 + 12
        draw.text((bx + 1, by + 1), btxt, font=bf, fill=(20, 20, 24, 180))
        draw.text((bx, by), btxt, font=bf, fill=TEXT_WHITE)

        # 左半边内容：区域名 + 探索度 + 进度条 + 四项采集数
        draw.text((cx1 + 20, cy1 + 14), rc["name"], font=fonts.get(23, bold=True), fill=TEXT_DARK)
        name_w = _tw(rc["name"], fonts.get(23, bold=True))
        draw.text((cx1 + 26 + name_w, cy1 + 16), "›", font=fonts.get(21, bold=False), fill=TEXT_MUTED)

        bar_x1 = cx1 + 20
        bar_x2 = bg_x1 - 8
        draw.text((bar_x1, cy1 + 52), "探索度", font=fonts.get(14, bold=False), fill=TEXT_SUB)
        sc_txt = f"{rc['score']:,}"
        sc_font = fonts.get(17, bold=True)
        is_gold_bar = rc["score"] >= 9000
        bar_color = (182, 142, 72) if is_gold_bar else (42, 42, 44)
        draw.text((bar_x2 - _tw(sc_txt, sc_font), cy1 + 49), sc_txt, font=sc_font, fill=(166, 122, 48) if is_gold_bar else TEXT_DARK)

        # 截图同款细长进度条
        bar_y = cy1 + 74
        draw.rounded_rectangle([(bar_x1, bar_y), (bar_x2, bar_y + 6)], radius=3, fill=(228, 224, 216, 255))
        fill_ratio = min(1.0, max(0.06, rc["avg_per"]))
        fill_w = max(12, int((bar_x2 - bar_x1) * fill_ratio))
        draw.rounded_rectangle([(bar_x1, bar_y), (bar_x1 + fill_w, bar_y + 6)], radius=3, fill=(*bar_color, 255))

        # 进度条下方：众生游历 4 项采集紧凑展示
        col_items = [
            ("宝箱", rc["box"]),
            ("蹊跷", rc["qiqiao"]),
            ("猫戏", rc["cat"]),
            ("妙妙喵", rc["miao"]),
        ]
        cf_lbl = fonts.get(13, bold=False)
        cf_val = fonts.get(14, bold=True)
        cur_x = bar_x1
        for ci, (clbl, cval) in enumerate(col_items):
            if ci > 0:
                draw.text((cur_x, cy1 + 94), "·", font=cf_lbl, fill=(186, 180, 170))
                cur_x += 12
            draw.text((cur_x, cy1 + 94), clbl, font=cf_lbl, fill=TEXT_SUB)
            cur_x += int(_tw(clbl, cf_lbl)) + 3
            vs = str(cval)
            draw.text((cur_x, cy1 + 93), vs, font=cf_val, fill=TEXT_DARK)
            cur_x += int(_tw(vs, cf_val)) + 10

        # 上下分隔线
        draw.line([(cx1 + 1, split_y), (cx2 - 1, split_y)], fill=(230, 225, 216, 255), width=1)

        # 下半条：武林录 6 项进度（镇守 / 侠迹 / 众生 / 万事知 / 据点 / 野外首领）
        wl_list = rc["wulinlu"]
        col6 = (cx2 - cx1 - 24) / 6.0
        for wi, witem in enumerate(wl_list):
            wx1 = cx1 + 12 + int(wi * col6)
            wx2 = cx1 + 12 + int((wi + 1) * col6) - 8
            if wi > 0:
                draw.line([(wx1 - 4, split_y + 12), (wx1 - 4, cy2 - 12)], fill=(232, 227, 218, 255), width=1)
            wl_f = fonts.get(12, bold=False)
            wp_f = fonts.get(13, bold=True)
            pct_txt = f"{witem['pct_int']}%" if witem["has_data"] else "--"
            pct_col = TEXT_GOLD_DARK if (witem["has_data"] and witem["pct_int"] >= 100) else TEXT_DARK
            draw.text((wx1 + 4, split_y + 9), witem["label"], font=wl_f, fill=TEXT_SUB)
            draw.text((wx2 - _tw(pct_txt, wp_f) - 2, split_y + 8), pct_txt, font=wp_f, fill=pct_col)

            # 迷你进度条
            mby = split_y + 33
            draw.rounded_rectangle([(wx1 + 4, mby), (wx2 - 2, mby + 4)], radius=2, fill=(228, 223, 214, 255))
            if witem["has_data"] and witem["per"] > 0:
                mfw = max(6, int((wx2 - wx1 - 6) * min(1.0, witem["per"])))
                mcol = (182, 142, 72) if witem["pct_int"] >= 100 else (72, 74, 80)
                draw.rounded_rectangle([(wx1 + 4, mby), (wx1 + 4 + mfw, mby + 4)], radius=2, fill=(*mcol, 255))

        # 外边框压边确保整洁
        draw.rounded_rectangle([(cx1, cy1), (cx2, cy2)], radius=13, outline=(220, 214, 204, 255), width=1)
        y += card_h + card_gap

    # 页脚
    ts_str = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M") if fetched_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · 区域探索总览 · 同步于 {ts_str}（数据约 1 小时延迟）"
    ff = fonts.get(13, bold=False)
    draw.text(((CARD_W - _tw(foot, ff)) / 2, total_h - 32), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path


def _fmt_ymd(raw: str) -> str:
    s = str(raw or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def _fmt_md(raw: str) -> str:
    s = str(raw or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[4:6]}-{s[6:]}"
    return s


async def render_goose_card(
    role_data: dict[str, Any],
    goose_data: dict[str, Any],
    qq_id: int,
    fetched_at: float,
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》武林造诣（鹅值）8 日趋势折线图与里程碑长图"""
    ensure_dirs()
    out_path = RENDERS_DIR / f"goose_{qq_id}.png"
    cache_key = f"{RENDER_CACHE_VER}|goose|{qq_id}|{fetched_at:.3f}" if fetched_at > 0 else ""
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    await game_configs.ensure_fresh()

    role_name = str(role_data.get("roleName") or "无名游侠")
    avatar_url = game_configs.get_avatar_url(role_data.get("roleAvatar"))
    cur_goose = int(role_data.get("xiuWeiKungFu") or 0) / 10000.0
    max_goose = int(role_data.get("maxXiuWeiKungFu") or 0) / 10000.0
    imgs = await _fetch_cached_images({avatar_url} if avatar_url else set())

    raw_list = goose_data.get("dataToolVoList") or []
    points: list[tuple[str, float]] = []
    for row in raw_list[-30:]:
        if isinstance(row, dict) and row.get("goose") is not None:
            points.append((str(row.get("date") or ""), int(row.get("goose") or 0) / 10000.0))

    if points:
        latest_g = points[-1][1]
        first_g = points[0][1]
        delta_g = latest_g - first_g
        if cur_goose <= 0:
            cur_goose = latest_g
    else:
        latest_g = cur_goose
        first_g = cur_goose
        delta_g = 0.0
    max_goose = max(max_goose, cur_goose, latest_g)

    # 里程碑（arrivalDateV2 优先）
    ms_raw = goose_data.get("arrivalDateV2") or {}
    milestones: list[tuple[float, str, str]] = []
    if isinstance(ms_raw, dict):
        for k, dstr in ms_raw.items():
            try:
                kv = float(k)
                milestones.append((kv, f"{k}鹅", _fmt_ymd(str(dstr))))
            except Exception:
                pass
    milestones.sort(key=lambda x: x[0])

    # 布局高度计算
    paper_bg = (243, 240, 234)
    warm_tile = (248, 246, 241)
    header_h = 86
    summary_h = 94
    chart_box_h = 310
    ms_cols = 4
    ms_rows = max(1, (len(milestones) + ms_cols - 1) // ms_cols) if milestones else 0
    ms_box_h = (56 + ms_rows * 66 + 8) if milestones else 0
    total_h = PAD + header_h + 14 + summary_h + 14 + chart_box_h + (14 + ms_box_h if ms_box_h else 0) + 46

    surface = _HiDPICanvas(CARD_W, total_h, (*paper_bg, 255))
    draw = surface.draw

    # 1. 顶部墨金标题栏
    y = PAD
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
    av_im = imgs.get(avatar_url)
    if av_im is not None:
        surface.paste_fit(av_im, (PAD + 16, y + 15), (56, 56), radius=10)
    draw.text((PAD + 86, y + 15), f"{role_name} · 武林造诣趋势", font=fonts.get(23, bold=True), fill=TEXT_WHITE)
    draw.text((PAD + 86, y + 50), "近期造诣成长曲线与全档位里程碑", font=fonts.get(15, bold=False), fill=(185, 189, 198))

    g_pill = f"当前 {cur_goose:.3f}鹅"
    gf = fonts.get(18, bold=True)
    gw = int(_tw(g_pill, gf)) + 26
    draw.rounded_rectangle(
        [(CARD_W - PAD - 16 - gw, y + 25), (CARD_W - PAD - 16, y + 61)],
        radius=18,
        fill=(54, 58, 66, 255),
        outline=(212, 178, 110, 175),
        width=1,
    )
    draw.text((CARD_W - PAD - 16 - gw + 13, y + 31), g_pill, font=gf, fill=TEXT_GOLD)

    # 2. 三格核心指标卡
    y += header_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + summary_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
    delta_sign = "+" if delta_g > 0 else ""
    delta_txt = f"{delta_sign}{delta_g:.3f}鹅"
    last_ms_val = milestones[-1][1] if milestones else "-"
    last_ms_date = f"达成于 {milestones[-1][2]}" if milestones else "暂无记录"
    top3 = [
        ("历史最高造诣", f"{max_goose:.3f}鹅", f"当前备战 {cur_goose:.3f}鹅", TEXT_GOLD_DARK),
        (f"近{len(points) or 8}日变化", delta_txt, f"{first_g:.3f} → {latest_g:.3f}", (36, 138, 86) if delta_g > 0 else TEXT_DARK),
        ("最高里程碑", last_ms_val, last_ms_date, TEXT_DARK),
    ]
    col3 = INNER_W // 3
    for idx, (lbl, val, sub, vcol) in enumerate(top3):
        cx = PAD + idx * col3 + col3 // 2
        if idx > 0:
            lx = PAD + idx * col3
            draw.line([(lx, y + 18), (lx, y + summary_h - 18)], fill=(234, 229, 220, 255), width=1)
        lf = fonts.get(13, bold=True)
        vf = fonts.get(24, bold=True)
        sf = fonts.get(12, bold=False)
        draw.text((cx - _tw(lbl, lf) / 2, y + 13), lbl, font=lf, fill=TEXT_SUB)
        draw.text((cx - _tw(val, vf) / 2, y + 35), val, font=vf, fill=vcol)
        draw.text((cx - _tw(sub, sf) / 2, y + 68), sub, font=sf, fill=TEXT_MUTED)

    # 3. 折线趋势图卡片
    y += summary_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + chart_box_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
    draw.rounded_rectangle([(PAD + 16, y + 17), (PAD + 20, y + 36)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    draw.text((PAD + 28, y + 14), f"近{len(points) or 8}日武林造诣走势", font=fonts.get(19, bold=True), fill=TEXT_DARK)

    plot_x1 = PAD + 86
    plot_x2 = CARD_W - PAD - 34
    plot_y1 = y + 70
    plot_y2 = y + chart_box_h - 42

    if not points:
        draw.text((plot_x1 + 160, (plot_y1 + plot_y2) // 2 - 10), "暂无近期造诣曲线数据", font=fonts.get(16, bold=False), fill=TEXT_MUTED)
    else:
        vals = [p[1] for p in points]
        v_min, v_max = min(vals), max(vals)
        span = v_max - v_min
        if span < 0.01:
            pad_v = 0.02
        else:
            pad_v = span * 0.28
        y_low = max(0.0, v_min - pad_v)
        y_high = v_max + pad_v

        # 4 条水平辅助线与左侧 Y 轴刻度
        grid_steps = 4
        yf_axis = fonts.get(12, bold=False)
        for g_i in range(grid_steps + 1):
            frac = g_i / grid_steps
            gy = plot_y2 - frac * (plot_y2 - plot_y1)
            gv = y_low + frac * (y_high - y_low)
            draw.line([(plot_x1, gy), (plot_x2, gy)], fill=(238, 234, 226, 255), width=1)
            lbl_y = f"{gv:.3f}"
            draw.text((plot_x1 - _tw(lbl_y, yf_axis) - 10, gy - 7), lbl_y, font=yf_axis, fill=TEXT_MUTED)

        # 计算各节点坐标
        n_pts = len(points)
        coords: list[tuple[float, float]] = []
        for idx, (_, val) in enumerate(points):
            px = plot_x1 + (idx / max(1, n_pts - 1)) * (plot_x2 - plot_x1) if n_pts > 1 else (plot_x1 + plot_x2) / 2
            py = plot_y2 - ((val - y_low) / max(1e-6, y_high - y_low)) * (plot_y2 - plot_y1)
            coords.append((px, py))

        # 柔和暖金面积阴影
        if len(coords) >= 2:
            poly_pts = [(coords[0][0], plot_y2)] + coords + [(coords[-1][0], plot_y2)]
            # 在独立 RGBA 层绘制半透明多边形并合成，防止破坏不透明底色
            ov = Image.new("RGBA", surface.image.size, (0, 0, 0, 0))
            ov_draw = _HiDPIDraw(ov, surface.s)
            ov_draw.polygon(poly_pts, fill=(214, 174, 102, 46))
            surface.image.alpha_composite(ov, (0, 0))

            # 主折线
            for i in range(len(coords) - 1):
                draw.line([coords[i], coords[i + 1]], fill=(186, 134, 42, 255), width=3)

        # 节点圆点 + 智能防重叠数值标签 + X 轴日期
        xf_axis = fonts.get(12, bold=False)
        vf_pt = fonts.get(12, bold=True)
        n_pts = len(points)
        dense_mode = n_pts > 10
        x_step = max(1, (n_pts - 1) // 6) if dense_mode else 1
        max_idx = max(range(n_pts), key=lambda k: points[k][1])
        min_idx = min(range(n_pts), key=lambda k: points[k][1])
        last_val_x = -9999.0
        last_date_x = -9999.0

        for idx, ((d_raw, val), (px, py)) in enumerate(zip(points, coords)):
            is_last = idx == n_pts - 1
            is_key = is_last or idx == 0 or idx == max_idx or idx == min_idx
            r_out = (5 if is_last else 3) if dense_mode else (6 if is_last else 5)
            r_in = 2 if dense_mode else 3
            if not dense_mode or is_key or abs(val - points[idx - 1][1]) > 0.002:
                draw.ellipse([(px - r_out, py - r_out), (px + r_out, py + r_out)], fill=(186, 134, 42, 255))
                draw.ellipse([(px - r_in, py - r_in), (px + r_in, py + r_in)], fill=(255, 255, 255, 255))

            # 智能标注数值：首/尾/最高/最低或显著跳变，且确保水平间隔 >= 54px 不重叠
            if dense_mode:
                want_val = is_key or (idx > 0 and abs(val - points[idx - 1][1]) >= 0.025)
            else:
                want_val = is_last or idx == 0 or abs(val - points[idx - 1][1]) > 0.0005

            if want_val:
                vs = f"{val:.3f}"
                vw = _tw(vs, vf_pt)
                if idx == 0:
                    vx = px - 4
                elif is_last:
                    vx = px - vw + 8
                else:
                    vx = px - vw / 2
                if not is_last and dense_mode and (coords[-1][0] - px < 58):
                    want_val = False
                if want_val and (is_last or (vx - last_val_x >= 54)):
                    draw.text((vx, py - 24), vs, font=vf_pt, fill=TEXT_GOLD_DARK if is_last else TEXT_DARK)
                    last_val_x = vx

            # 智能标注 X 轴日期：30 天模式抽稀展示首尾 + 均匀 6~7 个刻度
            want_date = (not dense_mode) or is_last or idx == 0 or (idx % x_step == 0)
            if want_date:
                ds = _fmt_md(d_raw)
                dw = _tw(ds, xf_axis)
                dx = px - dw / 2
                if is_last or (dx - last_date_x >= 46):
                    # 防止倒数第二个刻度与最后一个刻度重叠
                    if not is_last and dense_mode and (coords[-1][0] - px < 44):
                        continue
                    draw.text((dx, plot_y2 + 12), ds, font=xf_axis, fill=TEXT_DARK if is_last else TEXT_SUB)
                    last_date_x = dx

    # 4. 造诣突破里程碑墙
    if milestones:
        y += chart_box_h + 14
        draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + ms_box_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
        draw.rounded_rectangle([(PAD + 16, y + 17), (PAD + 20, y + 36)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
        draw.text((PAD + 28, y + 14), "武林造诣突破里程碑", font=fonts.get(19, bold=True), fill=TEXT_DARK)

        badge_ms = f"已达成 {len(milestones)} 档"
        bf_m = fonts.get(13, bold=True)
        bw_m = int(_tw(badge_ms, bf_m)) + 18
        draw.rounded_rectangle([(CARD_W - PAD - 16 - bw_m, y + 15), (CARD_W - PAD - 16, y + 39)], radius=12, fill=(246, 241, 232, 255))
        draw.text((CARD_W - PAD - 16 - bw_m + 9, y + 18), badge_ms, font=bf_m, fill=TEXT_GOLD_DARK)

        ms_gap = 10
        ms_w = (INNER_W - 32 - ms_gap * (ms_cols - 1)) // ms_cols
        ms_h = 56
        for idx, (_, m_lbl, m_date) in enumerate(milestones):
            r, c = idx // ms_cols, idx % ms_cols
            mx = PAD + 16 + c * (ms_w + ms_gap)
            my = y + 52 + r * (ms_h + 10)
            is_top = idx == len(milestones) - 1
            bg_m = (250, 244, 232, 255) if is_top else (*warm_tile, 255)
            ol_m = (206, 174, 114, 255) if is_top else (232, 227, 218, 255)
            draw.rounded_rectangle([(mx, my), (mx + ms_w, my + ms_h)], radius=10, fill=bg_m, outline=ol_m, width=1)

            lf_v = fonts.get(18, bold=True)
            df_v = fonts.get(12, bold=False)
            draw.text((mx + (ms_w - _tw(m_lbl, lf_v)) / 2, my + 8), m_lbl, font=lf_v, fill=TEXT_GOLD_DARK if is_top else TEXT_DARK)
            draw.text((mx + (ms_w - _tw(m_date, df_v)) / 2, my + 34), m_date, font=df_v, fill=TEXT_SUB)

    # 页脚
    ts_str = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M") if fetched_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · 武林造诣趋势 · 同步于 {ts_str}（数据约 1 小时延迟）"
    ff = fonts.get(13, bold=False)
    draw.text(((CARD_W - _tw(foot, ff)) / 2, total_h - 30), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path


def build_top_entry(qq_id: int, role_name: str, role_avatar: str, data: dict[str, Any]) -> dict[str, Any]:
    """从单条本地缓存 regional_data 中提取排行榜条目"""
    cur_val = int(data.get("xiuWeiKungFu") or 0)
    max_val = int(data.get("maxXiuWeiKungFu") or 0)
    score_raw = cur_val if cur_val > 0 else max_val

    kf_main = game_configs.get_kongfu(data.get("kongfuMain"))
    kf_sub = game_configs.get_kongfu(data.get("kongfuSub"))
    main_lp = str(kf_main.get("liupai_name") or "")
    sub_lp = str(kf_sub.get("liupai_name") or "")
    liupai_label = resolve_liupai_label(main_lp, sub_lp)

    club_name = str(data.get("clubName") or "").strip()
    school_name = str(game_configs.get_school_info(data.get("school")).get("name") or "").strip()

    return {
        "qq_id": int(qq_id),
        "role_name": str(data.get("roleName") or role_name or "无名游侠"),
        "avatar_url": game_configs.get_avatar_url(data.get("roleAvatar") or role_avatar),
        "club_name": club_name,
        "school_name": school_name,
        "goose_raw": score_raw,
        "goose": score_raw / 10000.0,
        "liupai": liupai_label,
        "icon1_url": str(kf_main.get("pic_url") or ""),
        "icon2_url": str(kf_sub.get("pic_url") or ""),
    }


async def render_top_card(
    entries: list[dict[str, Any]],
    requester_qq: int,
    generated_at: float,
    out_name: str = "top_rank.png",
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》武林造诣榜 TOP 10 + 底部我的排名卡片"""
    await game_configs.ensure_fresh()

    # 按鹅力降序排序
    ranked = sorted(entries, key=lambda x: (-int(x.get("goose_raw") or 0), int(x.get("qq_id") or 0)))

    # 基于完整榜单快照生成指纹，所有上榜游侠数据未变动时直接复用上次渲染的 PNG
    ensure_dirs()
    out_path = RENDERS_DIR / out_name
    sig_src = "|".join(
        f"{it.get('qq_id')}:{it.get('goose_raw')}:{it.get('role_name')}:{it.get('club_name')}:{it.get('liupai')}:{it.get('avatar_url')}"
        for it in ranked
    )
    sig_hash = hashlib.md5(sig_src.encode("utf-8")).hexdigest()[:16]
    cache_key = f"{RENDER_CACHE_VER}|top|{requester_qq}|{sig_hash}"
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached
    total_count = len(ranked)
    top10 = ranked[:10]

    my_rank = 0
    my_entry: dict[str, Any] | None = None
    prev_entry: dict[str, Any] | None = None
    for i, item in enumerate(ranked, start=1):
        if int(item.get("qq_id") or 0) == int(requester_qq):
            my_rank = i
            my_entry = item
            if i > 1:
                prev_entry = ranked[i - 2]
            break

    # 收集需要下载的头像与双武学图标
    urls: set[str] = set()
    need_items = list(top10) + ([my_entry] if my_entry else [])
    for it in need_items:
        for k in ("avatar_url", "icon1_url", "icon2_url"):
            if it.get(k):
                urls.add(str(it[k]))
    imgs = await _fetch_cached_images(urls)

    # 布局高度计算
    paper_bg = (243, 240, 234)
    ink_badge = (42, 46, 54)
    gold_line = (206, 174, 114)

    header_h = 88
    list_head_h = 44
    row_h = 72
    rows_n = max(1, len(top10))
    list_box_h = list_head_h + rows_n * row_h + 12
    my_box_h = 104
    total_h = PAD + header_h + 14 + list_box_h + 14 + my_box_h + 44

    surface = _HiDPICanvas(CARD_W, total_h, (*paper_bg, 255))
    draw = surface.draw

    # 1. 顶部墨金标题栏
    y = PAD
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
    draw.rounded_rectangle([(PAD + 18, y + 20), (PAD + 23, y + 66)], radius=3, fill=(*TEXT_GOLD, 255))
    draw.text((PAD + 34, y + 16), "燕云十六声 · 武林造诣榜 TOP 10", font=fonts.get(24, bold=True), fill=TEXT_WHITE)
    draw.text((PAD + 34, y + 51), "全库绑定游侠排行 · 读取本地最新同步快照", font=fonts.get(14, bold=False), fill=(182, 186, 196))

    cnt_pill = f"共 {total_count} 位游侠上榜"
    cf = fonts.get(15, bold=True)
    cw = int(_tw(cnt_pill, cf)) + 24
    draw.rounded_rectangle(
        [(CARD_W - PAD - 18 - cw, y + 26), (CARD_W - PAD - 18, y + 60)],
        radius=17,
        fill=(54, 58, 66, 255),
        outline=(212, 178, 110, 175),
        width=1,
    )
    draw.text((CARD_W - PAD - 18 - cw + 12, y + 32), cnt_pill, font=cf, fill=TEXT_GOLD)

    # 2. TOP 10 主榜单卡片
    y += header_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + list_box_h)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)

    # 表头
    hf = fonts.get(13, bold=True)
    draw.text((PAD + 22, y + 14), "排名", font=hf, fill=TEXT_MUTED)
    draw.text((PAD + 84, y + 14), "游侠 / 百业", font=hf, fill=TEXT_MUTED)
    draw.text((PAD + 418, y + 14), "当前流派", font=hf, fill=TEXT_MUTED)
    g_head = "武林造诣"
    draw.text((CARD_W - PAD - 22 - _tw(g_head, hf), y + 14), g_head, font=hf, fill=TEXT_MUTED)
    draw.line([(PAD + 16, y + list_head_h), (CARD_W - PAD - 16, y + list_head_h)], fill=(234, 229, 220, 255), width=1)

    def draw_rank_row(
        row_y: int,
        rank_no: int,
        item: dict[str, Any],
        *,
        is_me_highlight: bool = False,
        skip_bg: bool = False,
    ) -> None:
        rx1, rx2 = PAD + 10, CARD_W - PAD - 10
        ry1, ry2 = row_y + 4, row_y + row_h - 4

        # 行背景（前三名淡金/淡银/淡铜，自己行微高亮）
        if not skip_bg:
            row_bg: tuple[int, int, int, int] | None = None
            if rank_no == 1:
                row_bg = (253, 247, 233, 255)
            elif rank_no == 2:
                row_bg = (245, 247, 250, 255)
            elif rank_no == 3:
                row_bg = (251, 245, 239, 255)
            elif is_me_highlight:
                row_bg = (249, 245, 236, 255)
            if row_bg is not None:
                ol = (224, 198, 144, 255) if (rank_no == 1 or is_me_highlight) else None
                draw.rounded_rectangle([(rx1, ry1), (rx2, ry2)], radius=10, fill=row_bg, outline=ol, width=1)

        # 排名徽章
        badge_cx = PAD + 36
        badge_cy = row_y + row_h // 2
        if rank_no in (1, 2, 3):
            medal_colors = {
                1: ((212, 160, 44, 255), (255, 250, 235)),
                2: ((146, 158, 174, 255), (255, 255, 255)),
                3: ((186, 122, 74, 255), (255, 248, 240)),
            }
            m_bg, m_fg = medal_colors[rank_no]
            draw.ellipse([(badge_cx - 16, badge_cy - 16), (badge_cx + 16, badge_cy + 16)], fill=m_bg)
            rf = fonts.get(17, bold=True)
            rs = str(rank_no)
            draw.text((badge_cx - _tw(rs, rf) / 2, badge_cy - 11), rs, font=rf, fill=m_fg)
        else:
            rf = fonts.get(17, bold=True)
            rs = str(rank_no)
            draw.text((badge_cx - _tw(rs, rf) / 2, badge_cy - 11), rs, font=rf, fill=TEXT_SUB)

        # 头像
        av_s = 46
        av_x = PAD + 74
        av_y = row_y + (row_h - av_s) // 2
        av_im = imgs.get(str(item.get("avatar_url") or ""))
        if av_im is not None:
            surface.paste_fit(av_im, (av_x, av_y), (av_s, av_s), radius=9)
        else:
            draw.rounded_rectangle([(av_x, av_y), (av_x + av_s, av_y + av_s)], radius=9, fill=(210, 206, 198, 255))

        # 角色名 + 百业
        name_x = av_x + av_s + 12
        name_max_w = 270
        nf = fonts.get(17, bold=True)
        rname = _trunc(str(item.get("role_name") or "无名游侠"), nf, name_max_w)
        draw.text((name_x, row_y + 13), rname, font=nf, fill=TEXT_DARK)

        sub_parts = []
        if item.get("club_name"):
            sub_parts.append(str(item["club_name"]))
        if item.get("school_name"):
            sub_parts.append(str(item["school_name"]))
        sub_txt = "  ·  ".join(sub_parts) or "江湖散人"
        draw.text((name_x, row_y + 39), _trunc(sub_txt, fonts.get(13, bold=False), name_max_w), font=fonts.get(13, bold=False), fill=TEXT_SUB)

        # 流派双武学图标（2 枚精致墨玉小框）+ 流派名胶囊
        ic_s = 36
        ic_y = row_y + (row_h - ic_s) // 2
        ic1_x = PAD + 414
        ic2_x = ic1_x + ic_s + 6
        for ix, ikey in ((ic1_x, "icon1_url"), (ic2_x, "icon2_url")):
            draw.rounded_rectangle([(ix, ic_y), (ix + ic_s, ic_y + ic_s)], radius=8, fill=(*ink_badge, 255), outline=(*gold_line, 165), width=1)
            k_im = imgs.get(str(item.get(ikey) or ""))
            if k_im is not None:
                surface.paste_resize(k_im, (ix + 4, ic_y + 4), (ic_s - 8, ic_s - 8))

        lp_x = ic2_x + ic_s + 10
        lp_txt = str(item.get("liupai") or "无流派")
        lpf = fonts.get(13, bold=True)
        lp_s = _trunc(lp_txt, lpf, 108)
        lp_w = int(_tw(lp_s, lpf)) + 16
        lp_y = row_y + (row_h - 26) // 2
        draw.rounded_rectangle([(lp_x, lp_y), (lp_x + lp_w, lp_y + 26)], radius=13, fill=(244, 237, 224, 255))
        draw.text((lp_x + 8, lp_y + 4), lp_s, font=lpf, fill=TEXT_GOLD_DARK)

        # 鹅力数值（右对齐）
        g_txt = f"{float(item.get('goose') or 0.0):.3f}鹅"
        gf_val = fonts.get(20, bold=True)
        g_col = TEXT_GOLD_DARK if rank_no <= 3 else TEXT_DARK
        draw.text((CARD_W - PAD - 22 - _tw(g_txt, gf_val), row_y + 22), g_txt, font=gf_val, fill=g_col)

    if not top10:
        draw.text((PAD + 250, y + list_head_h + 24), "暂无已同步数据的绑定游侠", font=fonts.get(16, bold=False), fill=TEXT_MUTED)
    else:
        for idx, item in enumerate(top10, start=1):
            ry = y + list_head_h + 4 + (idx - 1) * row_h
            draw_rank_row(ry, idx, item, is_me_highlight=(int(item.get("qq_id") or 0) == int(requester_qq)))
            if idx < len(top10):
                draw.line([(PAD + 24, ry + row_h), (CARD_W - PAD - 24, ry + row_h)], fill=(241, 238, 232, 255), width=1)

    # 3. 底部独立「我的当前排名」卡片
    y += list_box_h + 14
    draw.rounded_rectangle(
        [(PAD, y), (CARD_W - PAD, y + my_box_h)],
        radius=14,
        fill=(252, 248, 240, 255),
        outline=(*gold_line, 235),
        width=2,
    )
    if my_entry is not None and my_rank > 0:
        # 顶部小条提示我的名次与追赶差距
        diff_parts = [f"我的排名：第 {my_rank} 名 / 共 {total_count} 人"]
        if my_rank == 1:
            diff_parts.append("独步武林 · 稳居榜首")
        elif my_rank == 11 and prev_entry is not None:
            gap_top10 = max(0.0, float(prev_entry["goose"]) - float(my_entry["goose"]))
            diff_parts.append(f"距前十（第10名）仅差 {gap_top10:.3f}鹅")
        elif prev_entry is not None:
            gap_prev = max(0.0, float(prev_entry["goose"]) - float(my_entry["goose"]))
            diff_parts.append(f"距上一名差 {gap_prev:.3f}鹅")
            if my_rank > 11 and len(top10) >= 10:
                gap_top10 = max(0.0, float(top10[9]["goose"]) - float(my_entry["goose"]))
                diff_parts.append(f"距前十差 {gap_top10:.3f}鹅")
        top_hint = "   ·   ".join(diff_parts)
        draw.text((PAD + 20, y + 10), top_hint, font=fonts.get(13, bold=True), fill=TEXT_GOLD_DARK)
        draw.line([(PAD + 16, y + 32), (CARD_W - PAD - 16, y + 32)], fill=(236, 226, 206, 255), width=1)
        draw_rank_row(y + 32, my_rank, my_entry, skip_bg=True)
    else:
        draw.text((PAD + 24, y + 26), "我的当前排名：尚未上榜", font=fonts.get(18, bold=True), fill=TEXT_DARK)
        draw.text(
            (PAD + 24, y + 58),
            "你尚未绑定角色或暂无数据快照，私聊机器人发送 /绑定 或 /教程 即可加入武林造诣榜！",
            font=fonts.get(14, bold=False),
            fill=TEXT_SUB,
        )

    # 页脚
    ts_str = datetime.fromtimestamp(generated_at).strftime("%Y-%m-%d %H:%M") if generated_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · 武林造诣榜 TOP 10 · 生成于 {ts_str}（基于本地缓存快照）"
    ff = fonts.get(13, bold=False)
    draw.text(((CARD_W - _tw(foot, ff)) / 2, total_h - 30), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path
