from __future__ import annotations

import asyncio
import hashlib
import http.cookiejar
import io
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
from PIL import Image, ImageDraw

from app.config import CONFIGS_CACHE_DIR, RENDERS_DIR, config_store, ensure_dirs
from app.db import DashenBinding, db

logger = logging.getLogger(__name__)

PRODUCT = "godlike_web"
DS_HOME = "https://ds.163.com"
ACT_ORIGIN = "https://act.ds.163.com"
INF_BASE = "https://inf.ds.163.com"
DATAMS_BASE = "https://datamsapi.ds.163.com"
APP_KEY = "h72"
REPORT_TOKEN_TTL_SEC = 20 * 3600  # 官方 24h，本地提前至 20h 自动刷新

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

DS_DICT_URLS: dict[str, str] = {
    "liupai": "https://s.166.net/config/ds_h72/liupai_data.json",
    "kongfu": "https://s.166.net/config/ds_h72/kongfu_data.json",
}


class DashenApiError(RuntimeError):
    """网易大神接口调用异常"""


class DashenAuthExpiredError(DashenApiError):
    """网易大神 URS 登录态已失效，需要重新扫码绑定"""


@dataclass
class QrSession:
    qq_id: int
    qr_uuid: str
    qr_image_path: Path
    cookies: httpx.Cookies
    device_id: str
    created_at: float


def serialize_cookies(cookies: httpx.Cookies) -> str:
    """将 httpx.Cookies（底层 CookieJar）序列化为 JSON 字符串以持久化入库"""
    items: list[dict[str, Any]] = []
    for c in cookies.jar:
        items.append(
            {
                "name": c.name,
                "value": c.value or "",
                "domain": c.domain or "",
                "path": c.path or "/",
                "expires": c.expires,
                "secure": bool(c.secure),
            }
        )
    return json.dumps(items, ensure_ascii=False)


def deserialize_cookies(raw_json: str) -> httpx.Cookies:
    """从数据库 JSON 字符串还原带完整 domain/path 属性的 httpx.Cookies"""
    cookies = httpx.Cookies()
    if not raw_json:
        return cookies
    try:
        items = json.loads(raw_json)
        if not isinstance(items, list):
            return cookies
        for item in items:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            domain = str(item.get("domain") or "")
            cookie = http.cookiejar.Cookie(
                version=0,
                name=str(item["name"]),
                value=str(item.get("value") or ""),
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=bool(domain),
                domain_initial_dot=domain.startswith("."),
                path=str(item.get("path") or "/"),
                path_specified=True,
                secure=bool(item.get("secure")),
                expires=item.get("expires"),
                discard=False,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
            cookies.jar.set_cookie(cookie)
    except Exception as exc:
        logger.warning("反序列化网易大神 Cookie 失败: %s", exc)
    return cookies


def _get_cookie_value(cookies: httpx.Cookies, name: str) -> str:
    for c in cookies.jar:
        if c.name == name and c.value:
            return c.value
    return ""


def _parse_jsonp(raw: str) -> dict[str, Any]:
    match = re.search(r"\((\{.*\})\)\s*;?\s*$", raw.strip(), re.S)
    if not match:
        raise DashenApiError(f"无法解析扫码接口返回内容: {raw[:160]}")
    return json.loads(match.group(1))


def _extract_avatar_id_from_icon(icon_url: str) -> str:
    """从 https://app-res.ds.163.com/appresource/h72/71042.png 中提取头像 ID"""
    m = re.search(r"/(\d+)\.(?:png|jpg|jpeg|webp)", str(icon_url or ""), re.I)
    return m.group(1) if m else ""


def _build_qr_card_image(qr_bytes: bytes, out_path: Path) -> Path:
    """将官方 200x200 二维码无损整数倍放大并包装成高辨识度扫码卡片"""
    ensure_dirs()
    from app.renderer import fonts, _tw

    qr_im = Image.open(io.BytesIO(qr_bytes)).convert("RGBA")
    # 使用 NEAREST 保持二维码边缘绝对锐利
    qr_big = qr_im.resize((360, 360), Image.Resampling.NEAREST)

    w, h = 440, 500
    card = Image.new("RGBA", (w, h), (250, 248, 243, 255))
    draw = ImageDraw.Draw(card)

    # 顶部墨金饰条
    draw.rectangle([(0, 0), (w, 58)], fill=(33, 35, 40, 255))
    draw.rectangle([(0, 56), (w, 59)], fill=(214, 176, 102, 255))

    # 注意 fonts.get(n) 返回 2x 物理字号，这里画在 1x 画布上直接传一半字号即可
    tf = fonts.get(10, bold=True)
    sf = fonts.get(7, bold=False)
    title = "网易大神扫码绑定 · 燕云十六声"
    tb = tf.getbbox(title)
    draw.text(((w - (tb[2] - tb[0])) / 2, (56 - (tb[3] - tb[1])) / 2 - tb[1]), title, font=tf, fill=(248, 245, 236))

    # 白底二维码框
    draw.rounded_rectangle([(32, 76), (w - 32, 452)], radius=12, fill=(255, 255, 255, 255), outline=(224, 218, 206, 255), width=2)
    card.paste(qr_big, ((w - 360) // 2, 84), qr_big)

    tip = "请打开手机【网易大神 App】扫一扫（3 分钟内有效）"
    sb = sf.getbbox(tip)
    draw.text(((w - (sb[2] - sb[0])) / 2, 466 - sb[1]), tip, font=sf, fill=(96, 100, 108))

    card.convert("RGB").save(out_path, format="PNG")
    return out_path


class DashenApiClient:
    """网易大神 Web 扫码登录 + 侠境/试剑 PVE 战报异步客户端"""

    def __init__(self) -> None:
        self._dict_cache: dict[str, dict[str, Any]] = {}
        self._dict_loaded_at: float = 0.0
        self._active_qr_tasks: dict[int, asyncio.Task[None]] = {}
        self._user_locks: dict[int, asyncio.Lock] = {}

    def _get_lock(self, qq_id: int) -> asyncio.Lock:
        lock = self._user_locks.get(qq_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[qq_id] = lock
        return lock

    def register_qr_task(self, qq_id: int, task: asyncio.Task[None]) -> None:
        old = self._active_qr_tasks.get(qq_id)
        if old is not None and not old.done():
            old.cancel()
        self._active_qr_tasks[qq_id] = task

        def _cleanup(t: asyncio.Task[None]) -> None:
            if self._active_qr_tasks.get(qq_id) is t:
                self._active_qr_tasks.pop(qq_id, None)

        task.add_done_callback(_cleanup)

    # ==================== 1. 扫码登录流程 ====================

    async def start_qr_session(self, qq_id: int) -> QrSession:
        """向 q.reg.163.com 申请登录二维码并生成高清扫码卡片 PNG"""
        cookies = httpx.Cookies()
        device_id = uuid.uuid4().hex
        headers = {"User-Agent": BROWSER_UA, "Referer": f"{DS_HOME}/"}

        async with httpx.AsyncClient(cookies=cookies, timeout=15.0, headers=headers) as client:
            r1 = await client.get(
                "https://q.reg.163.com/qrcode/getqrcodeid/",
                params={"product": PRODUCT, "callback": f"_jp{int(time.time() * 1000)}"},
            )
            r1.raise_for_status()
            res = _parse_jsonp(r1.text)
            if str(res.get("retCode")) != "200" or not res.get("content"):
                raise DashenApiError(f"获取网易大神二维码失败: {res.get('retCode')}")

            content = json.loads(res["content"])
            qr_uuid = str((content.get("l") or {}).get("i") or "")
            if not qr_uuid:
                raise DashenApiError("二维码接口返回缺少 uuid")

            qr_img_url = (
                f"https://q.reg.163.com/qrcode/getGeneralUrlQrcode"
                f"?uuid={qr_uuid}&size=200&url={DS_HOME}&url2={DS_HOME}&product={PRODUCT}"
            )
            r2 = await client.get(qr_img_url)
            r2.raise_for_status()
            qr_bytes = r2.content

        out_path = RENDERS_DIR / f"ds_qr_{qq_id}.png"
        _build_qr_card_image(qr_bytes, out_path)
        return QrSession(
            qq_id=qq_id,
            qr_uuid=qr_uuid,
            qr_image_path=out_path,
            cookies=cookies,
            device_id=device_id,
            created_at=time.time(),
        )

    async def poll_qr_and_bind(
        self,
        session: QrSession,
        *,
        timeout_sec: float = 180.0,
        on_scanned: Callable[[], Awaitable[None]] | None = None,
    ) -> DashenBinding:
        """异步轮询等待手机扫码确认、兑换三层凭证并定位燕云十六声(h72)角色入库"""
        headers = {"User-Agent": BROWSER_UA, "Referer": f"{DS_HOME}/"}
        deadline = time.time() + timeout_sec
        confirmed = False
        scanned_notified = False

        try:
            async with httpx.AsyncClient(cookies=session.cookies, timeout=15.0, headers=headers) as client:
                # 阶段 A：等待扫码
                while True:
                    if time.time() > deadline:
                        raise DashenApiError("二维码已超时失效，请重新发送 /扫码绑定 获取新码。")
                    r = await client.get(
                        "https://q.reg.163.com/qrcode/qrcodeauthstatus",
                        params={
                            "product": PRODUCT,
                            "uuid": session.qr_uuid,
                            "callback": f"_jp{int(time.time() * 1000)}",
                        },
                    )
                    st = _parse_jsonp(r.text)
                    code = str(st.get("retCode", ""))
                    if code == "408":
                        await asyncio.sleep(2.0)
                        continue
                    if code == "409":
                        if on_scanned and not scanned_notified:
                            scanned_notified = True
                            try:
                                await on_scanned()
                            except Exception:
                                pass
                        break
                    if code == "200":
                        confirmed = True
                        break
                    raise DashenApiError("二维码已过期或失效，请重新发送 /扫码绑定。")

                # 阶段 B：等待手机点击确认登录
                while True:
                    if time.time() > deadline:
                        raise DashenApiError("等待手机确认登录超时，请重新发送 /扫码绑定。")
                    r = await client.get(
                        "https://q.reg.163.com/qrcode/qrcodeauth",
                        params={
                            "product": PRODUCT,
                            "uuid": session.qr_uuid,
                            "newQrCode": "1",
                            "callback": f"_jp{int(time.time() * 1000)}",
                        },
                    )
                    auth = _parse_jsonp(r.text)
                    code = str(auth.get("retCode", ""))
                    if code == "409":
                        await asyncio.sleep(2.0)
                        continue
                    if code == "200":
                        break
                    if confirmed and code == "408":
                        await asyncio.sleep(1.0)
                        continue
                    raise DashenApiError(f"等待确认授权失败（状态码 {code}），请重新扫码。")

                # 阶段 C：兑换 .163.com URS 登录 Cookie
                r_ck = await client.get(
                    "https://q.reg.163.com/qrcode/qrcodeSetCookie",
                    params={
                        "product": PRODUCT,
                        "uuid": session.qr_uuid,
                        "url": DS_HOME,
                        "url2": DS_HOME,
                        "callback": f"_jp{int(time.time() * 1000)}",
                    },
                )
                ck_res = _parse_jsonp(r_ck.text)
                if str(ck_res.get("retCode")) != "200":
                    raise DashenApiError(f"兑换网易通行证登录态失败: {ck_res.get('retCode')}")

                # 阶段 D：初始化 XSRF + 兑换大神 Web 会话（GOD_UUID / JSESSIONID）
                user = await self._web_login_with_client(client, session.device_id)
                uid = str(user.get("uid") or _get_cookie_value(client.cookies, "GOD_UUID") or "")
                ds_nick = str(user.get("nick") or "")
                if not uid:
                    raise DashenApiError("网易大神登录成功但未获取到 UID，请重试。")

                # 阶段 E：查询绑定游戏角色并筛选燕云十六声 (h72)
                bind_res = await self._inf_post(client, "/v1/web/role-list-query/getBindList", {}, session.device_id, uid)
                if bind_res.get("code") != 200:
                    raise DashenApiError(f"获取大神绑定角色列表失败: {bind_res.get('errmsg') or bind_res.get('code')}")

                roles = bind_res.get("result") or []
                h72_roles = [r for r in roles if isinstance(r, dict) and r.get("appKey") == APP_KEY]
                if not h72_roles:
                    raise DashenApiError("你的网易大神账号尚未绑定《燕云十六声》角色，请先在网易大神 App 中绑定角色后再扫码。")

                # 优先选择常用角色（oftenUsed）
                role = next((r for r in h72_roles if r.get("oftenUsed")), h72_roles[0])
                role_id = str(role.get("roleId") or "")
                server_id = str(role.get("server") or "")
                role_name = str(role.get("nick") or "无名游侠")
                role_avatar = _extract_avatar_id_from_icon(str(role.get("icon") or ""))

                # 阶段 F：顺手换取首张 weekly reportToken，确保开箱即用
                report_token = ""
                report_dts = ""
                report_token_at = 0.0
                try:
                    tok_res = await self._inf_post(
                        client,
                        "/v1/web/game/report/getReportToken",
                        {
                            "appKey": APP_KEY,
                            "roleId": role_id,
                            "server": server_id,
                            "source": 1,
                            "type": "weekly",
                        },
                        session.device_id,
                        uid,
                    )
                    if tok_res.get("code") == 200 and isinstance(tok_res.get("result"), dict):
                        report_token = str(tok_res["result"].get("token") or "")
                        report_dts = str(tok_res["result"].get("day") or "")
                        if report_token:
                            report_token_at = time.time()
                except Exception as exc:
                    logger.warning("扫码绑定后预换 reportToken 失败（不影响绑定）: %s", exc)

                binding = DashenBinding(
                    qq_id=session.qq_id,
                    uid=uid,
                    ds_nick=ds_nick,
                    role_id=role_id,
                    role_name=role_name,
                    role_avatar=role_avatar,
                    server_id=server_id,
                    device_id=session.device_id,
                    cookies_json=serialize_cookies(client.cookies),
                    report_token=report_token,
                    report_dts=report_dts,
                    report_token_at=report_token_at,
                )
                db.upsert_dashen_binding(binding)
                db.clear_dashen_cache(session.qq_id)
                return db.get_dashen_binding(session.qq_id) or binding
        finally:
            try:
                if session.qr_image_path.exists():
                    session.qr_image_path.unlink()
            except Exception:
                pass

    # ==================== 2. 大神 Web 签名请求与三层自动续期 ====================

    async def _init_xsrf(self, client: httpx.AsyncClient) -> str:
        await client.get(
            f"{INF_BASE}/v1/web/init/server/time",
            headers={"Origin": ACT_ORIGIN, "Referer": f"{ACT_ORIGIN}/"},
        )
        xsrf = _get_cookie_value(client.cookies, "GL-XSRF-TOKEN")
        if not xsrf:
            raise DashenApiError("未能初始化网易大神 XSRF 令牌")
        return xsrf

    async def _inf_post(
        self,
        client: httpx.AsyncClient,
        path: str,
        payload: dict[str, Any],
        device_id: str,
        uid: str = "",
    ) -> dict[str, Any]:
        xsrf = _get_cookie_value(client.cookies, "GL-XSRF-TOKEN") or await self._init_xsrf(client)
        cur_uid = uid or _get_cookie_value(client.cookies, "GOD_UUID")
        body_str = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        checksum = hashlib.sha1((body_str + xsrf).encode("utf-8")).hexdigest()
        headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "Origin": ACT_ORIGIN,
            "Referer": f"{ACT_ORIGIN}/",
            "GL-DeviceId": device_id,
            "GL-ClientType": "60",
            "GL-X-XSRF-TOKEN": xsrf,
            "GL-Uid": cur_uid,
            "GL-CheckSum": checksum,
        }
        resp = await client.post(f"{INF_BASE}{path}", content=body_str.encode("utf-8"), headers=headers)
        if resp.status_code != 200:
            raise DashenApiError(f"网易大神接口返回 HTTP {resp.status_code}")
        return resp.json()

    async def _web_login_with_client(self, client: httpx.AsyncClient, device_id: str) -> dict[str, Any]:
        await self._init_xsrf(client)
        res = await self._inf_post(client, "/v1/web/base/login", {}, device_id)
        if res.get("code") != 200 or not isinstance(res.get("result"), dict):
            raise DashenAuthExpiredError("网易大神登录态已失效，请私聊发送 /扫码绑定 重新扫码。")
        result = res["result"]
        user = result.get("user") if isinstance(result.get("user"), dict) else result
        return user

    async def _ensure_report_token(
        self,
        binding: DashenBinding,
        *,
        force_refresh: bool = False,
    ) -> tuple[DashenBinding, str, str]:
        """三层凭证自愈机制：优先复用 20h 内 reportToken -> 失效重换 -> 会话过期自动用 URS Cookie 无感续期"""
        now = time.time()
        if (
            not force_refresh
            and binding.report_token
            and binding.report_dts
            and (now - binding.report_token_at) < REPORT_TOKEN_TTL_SEC
        ):
            return binding, binding.report_token, binding.report_dts

        async with self._get_lock(binding.qq_id):
            # 锁内二次检查，避免并发重复刷新
            latest = db.get_dashen_binding(binding.qq_id) or binding
            now = time.time()
            if (
                not force_refresh
                and latest.report_token
                and latest.report_dts
                and (now - latest.report_token_at) < REPORT_TOKEN_TTL_SEC
            ):
                return latest, latest.report_token, latest.report_dts

            cookies = deserialize_cookies(latest.cookies_json)
            device_id = latest.device_id or uuid.uuid4().hex
            headers = {"User-Agent": BROWSER_UA}

            async with httpx.AsyncClient(cookies=cookies, timeout=18.0, headers=headers) as client:
                payload = {
                    "appKey": APP_KEY,
                    "roleId": latest.role_id,
                    "server": latest.server_id,
                    "source": 1,
                    "type": "weekly",
                }
                res = await self._inf_post(client, "/v1/web/game/report/getReportToken", payload, device_id, latest.uid)
                if res.get("code") != 200 or not isinstance(res.get("result"), dict) or not res["result"].get("token"):
                    # 第 2 层无感续期：用第 1 层 .163.com URS Cookie 重登大神 Web 会话
                    if _get_cookie_value(client.cookies, "NTES_YD_SESS") or _get_cookie_value(client.cookies, "S_INFO"):
                        logger.info("QQ %s 大神 Web 会话过期，尝试使用 URS Cookie 自动无感续期", latest.qq_id)
                        await self._web_login_with_client(client, device_id)
                        res = await self._inf_post(client, "/v1/web/game/report/getReportToken", payload, device_id, latest.uid)
                    else:
                        raise DashenAuthExpiredError("网易大神登录态已失效，请私聊发送 /扫码绑定 重新扫码。")

                if res.get("code") != 200 or not isinstance(res.get("result"), dict) or not res["result"].get("token"):
                    raise DashenAuthExpiredError("网易大神登录态已过期，请私聊发送 /扫码绑定 重新扫码。")

                token = str(res["result"]["token"])
                dts = str(res["result"].get("day") or "")
                updated = (
                    db.update_dashen_binding_fields(
                        latest.qq_id,
                        device_id=device_id,
                        cookies_json=serialize_cookies(client.cookies),
                        report_token=token,
                        report_dts=dts,
                        report_token_at=time.time(),
                    )
                    or latest
                )
                return updated, token, dts

    async def _datams_post(
        self,
        binding: DashenBinding,
        path: str,
        extra_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """调用 datamsapi.ds.163.com 侠境/试剑数据接口（遇 token 失效自动重换并重试一次）"""
        cur_binding, token, dts = await self._ensure_report_token(binding, force_refresh=False)

        for attempt in range(2):
            payload: dict[str, Any] = {
                "token": token,
                "server": cur_binding.server_id,
                "roleId": cur_binding.role_id,
                "uid": cur_binding.uid,
                "dts": dts,
            }
            if extra_payload:
                payload.update(extra_payload)
            body_str = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)

            async with httpx.AsyncClient(timeout=18.0) as client:
                resp = await client.post(
                    f"{DATAMS_BASE}{path}",
                    content=body_str.encode("utf-8"),
                    headers={
                        "Content-Type": "application/json;charset=UTF-8",
                        "Origin": ACT_ORIGIN,
                        "Referer": f"{ACT_ORIGIN}/",
                        "User-Agent": BROWSER_UA,
                    },
                )

            if resp.status_code == 401 and attempt == 0:
                cur_binding, token, dts = await self._ensure_report_token(cur_binding, force_refresh=True)
                continue
            if resp.status_code != 200:
                raise DashenApiError(f"战报接口请求失败 (HTTP {resp.status_code})")

            body = resp.json()
            if body.get("code") == 0 and isinstance(body.get("data"), dict):
                return body["data"]

            if attempt == 0:
                cur_binding, token, dts = await self._ensure_report_token(cur_binding, force_refresh=True)
                continue

            msg = body.get("msg") or body.get("errmsg") or f"code={body.get('code')}"
            raise DashenApiError(f"战报接口返回异常：{msg}")

        raise DashenApiError("战报接口请求失败，请稍后重试")

    # ==================== 3. PVE 侠境/试剑业务接口 ====================

    async def get_pve_battle_list(
        self,
        binding: DashenBinding,
        *,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], bool, float]:
        """获取最近 20 场侠境/试剑通关列表与本周进度"""
        ttl = max(60, int(config_store.load().cache_ttl_minutes) * 60)
        if not force_refresh:
            cached, ts = db.get_cache(binding.qq_id, "ds_pve_list", ttl)
            if cached is not None:
                return cached, True, ts

        data = await self._datams_post(binding, "/v1/h72roletool/queryPveBattleList")
        ts = db.set_cache(binding.qq_id, "ds_pve_list", data)

        # 顺手同步最新角色名（如 roleInfo 中有返回）
        rinfo = data.get("roleInfo") if isinstance(data.get("roleInfo"), dict) else {}
        if rinfo and rinfo.get("roleName") and str(rinfo["roleName"]) != binding.role_name:
            db.update_dashen_binding_fields(binding.qq_id, role_name=str(rinfo["roleName"]))

        return data, False, ts

    async def get_pve_battle_detail(
        self,
        binding: DashenBinding,
        battle_id: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], bool, float]:
        """获取单场战报详情（历史战报永久不可变，默认缓存 7 天避免重复拉接口）"""
        bid = str(battle_id).strip()
        safe_key = f"ds_pve_detail_{hashlib.md5(bid.encode('utf-8')).hexdigest()[:16]}"
        if not force_refresh:
            cached, ts = db.get_cache(binding.qq_id, safe_key, 7 * 24 * 3600)
            if cached is not None:
                return cached, True, ts

        data = await self._datams_post(binding, "/v1/h72roletool/queryPveBattleDetail", {"battleId": bid})
        ts = db.set_cache(binding.qq_id, safe_key, data)
        return data, False, ts

    async def get_ds_dicts(self, force: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
        """获取网易大神公开流派与武学字典（带 24h 本地磁盘 + 内存缓存）"""
        ensure_dirs()
        now = time.time()
        if not force and self._dict_cache.get("liupai") and (now - self._dict_loaded_at) < 24 * 3600:
            return self._dict_cache["liupai"], self._dict_cache.get("kongfu") or {}

        # 先尝试从磁盘加载
        if not force and not self._dict_cache:
            for key in DS_DICT_URLS:
                p = CONFIGS_CACHE_DIR / f"ds_{key}.json"
                if p.exists():
                    try:
                        if (now - p.stat().st_mtime) < 24 * 3600:
                            self._dict_cache[key] = json.loads(p.read_text(encoding="utf-8"))
                    except Exception:
                        pass
            if self._dict_cache.get("liupai"):
                self._dict_loaded_at = now
                return self._dict_cache["liupai"], self._dict_cache.get("kongfu") or {}

        async with httpx.AsyncClient(timeout=15.0) as client:
            for key, url in DS_DICT_URLS.items():
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        parsed = resp.json()
                        if isinstance(parsed, dict):
                            self._dict_cache[key] = parsed
                            (CONFIGS_CACHE_DIR / f"ds_{key}.json").write_text(
                                json.dumps(parsed, ensure_ascii=False),
                                encoding="utf-8",
                            )
                except Exception as exc:
                    logger.warning("拉取网易大神字典 %s 失败: %s", key, exc)

        self._dict_loaded_at = now
        return self._dict_cache.get("liupai") or {}, self._dict_cache.get("kongfu") or {}


dashen_api = DashenApiClient()
