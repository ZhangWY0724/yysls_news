from __future__ import annotations

import base64
import io
import logging
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import qrcode
from bilibili_api import Credential, dynamic, opus, user

from app.config import storage

logger = logging.getLogger(__name__)

PASSPORT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"


class BiliService:
    """封装 B站扫码登录、凭据持久化与刷新、UP主信息与动态拉取"""

    def __init__(self) -> None:
        self._credential: Credential | None = None
        self._qr_key: str = ""
        self._qr_image_b64: str | None = None
        self._load_saved_credential()

    def _load_saved_credential(self) -> None:
        data = storage.load_credential_dict()
        if not data or not data.get("sessdata"):
            self._credential = None
            return
        self._credential = Credential(
            sessdata=data.get("sessdata"),
            bili_jct=data.get("bili_jct"),
            buvid3=data.get("buvid3"),
            buvid4=data.get("buvid4"),
            dedeuserid=data.get("dedeuserid"),
            ac_time_value=data.get("ac_time_value"),
        )

    def _save_credential(self, cred: Credential) -> None:
        self._credential = cred
        storage.save_credential_dict(
            {
                "sessdata": cred.sessdata,
                "bili_jct": cred.bili_jct,
                "buvid3": cred.buvid3,
                "buvid4": cred.buvid4,
                "dedeuserid": cred.dedeuserid,
                "ac_time_value": cred.ac_time_value,
            }
        )

    @property
    def credential(self) -> Credential | None:
        return self._credential

    def logout(self) -> None:
        self._credential = None
        self._qr_key = ""
        self._qr_image_b64 = None
        storage.clear_credential()

    async def get_login_status(self) -> dict[str, Any]:
        if not self._credential or not self._credential.sessdata:
            return {"logged_in": False, "user": None}

        try:
            valid = await self._credential.check_valid()
            if not valid:
                return {"logged_in": False, "user": None, "message": "登录凭据已失效，请重新扫码"}

            try:
                if self._credential.has_ac_time_value() and await self._credential.check_refresh():
                    await self._credential.refresh()
                    self._save_credential(self._credential)
            except Exception as exc:
                logger.warning("自动刷新凭据失败（不影响当前使用）: %s", exc)

            info = await user.get_self_info(self._credential)
            return {
                "logged_in": True,
                "user": {
                    "mid": info.get("mid"),
                    "name": info.get("name", ""),
                    "face": info.get("face", ""),
                    "level": info.get("level", 0),
                    "sign": info.get("sign", ""),
                },
            }
        except Exception as exc:
            logger.warning("检查登录状态失败: %s", exc)
            return {"logged_in": False, "user": None, "message": str(exc)}

    async def start_qrcode_login(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15.0, headers=PASSPORT_HEADERS, follow_redirects=True) as client:
            resp = await client.get(QR_GENERATE_URL)
            resp.raise_for_status()
            body = resp.json()

        if body.get("code") != 0:
            raise RuntimeError(body.get("message") or f"生成二维码失败 (code={body.get('code')})")

        data = body.get("data") or {}
        qr_url = str(data.get("url") or "")
        qr_key = str(data.get("qrcode_key") or "")
        if not qr_url or not qr_key:
            raise RuntimeError("B站返回的二维码数据不完整")

        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data(qr_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        self._qr_key = qr_key
        self._qr_image_b64 = f"data:image/png;base64,{b64}"
        return {
            "status": "scan",
            "message": "请使用哔哩哔哩 App 扫描二维码登录",
            "qrcode_image": self._qr_image_b64,
        }

    @staticmethod
    def _extract_cookies_from_client(client: httpx.AsyncClient) -> dict[str, str]:
        out: dict[str, str] = {}
        for k, v in client.cookies.items():
            if v:
                out[k.lower()] = v
        return out

    async def poll_qrcode_login(self) -> dict[str, Any]:
        if not self._qr_key:
            return {"status": "idle", "message": "尚未生成二维码"}

        try:
            async with httpx.AsyncClient(timeout=15.0, headers=PASSPORT_HEADERS, follow_redirects=True) as client:
                resp = await client.get(QR_POLL_URL, params={"qrcode_key": self._qr_key})
                resp.raise_for_status()
                body = resp.json()

                if body.get("code") != 0:
                    return {"status": "error", "message": body.get("message") or "检查扫码状态失败"}

                data = body.get("data") or {}
                code = int(data.get("code", -1))

                if code == 86101:
                    return {"status": "scan", "message": "等待手机扫码..."}
                if code == 86090:
                    return {"status": "confirm", "message": "已扫码，请在手机上点击确认登录"}
                if code == 86038:
                    self._qr_key = ""
                    return {"status": "timeout", "message": "二维码已过期，请重新生成"}
                if code != 0:
                    return {"status": "error", "message": data.get("message") or f"未知状态码: {code}"}

                # code == 0：登录成功，兼容提取 Set-Cookie / URL Query / crossDomain 跳转 Cookie
                ac_time_value = str(data.get("refresh_token") or "")
                cred_url = str(data.get("url") or "")

                cookie_map = self._extract_cookies_from_client(client)

                # 兼容旧版：如果 url query 中直接带有 Cookie 字段
                if cred_url and "?" in cred_url:
                    qs = parse_qs(urlparse(cred_url).query)
                    for k, vals in qs.items():
                        if vals and k.lower() not in cookie_map:
                            cookie_map[k.lower()] = vals[0]

                # 兼容新版 crossDomain 跳转：如果尚未拿到 sessdata，跟随 cred_url 获取 Set-Cookie
                if not cookie_map.get("sessdata") and cred_url.startswith("http"):
                    try:
                        await client.get(cred_url)
                        cookie_map.update(self._extract_cookies_from_client(client))
                    except Exception as exc:
                        logger.warning("跟随 crossDomain 链接失败: %s", exc)

                # 补充 buvid3 / buvid4，提升风控通过率
                buvid3 = cookie_map.get("buvid3", "")
                buvid4 = cookie_map.get("buvid4", "")
                if not buvid3 or not buvid4:
                    try:
                        spi_resp = await client.get(SPI_URL)
                        spi_data = (spi_resp.json() or {}).get("data") or {}
                        buvid3 = buvid3 or str(spi_data.get("b_3") or "")
                        buvid4 = buvid4 or str(spi_data.get("b_4") or "")
                    except Exception as exc:
                        logger.warning("获取 buvid 失败（不影响基础登录）: %s", exc)

                sessdata = cookie_map.get("sessdata", "")
                bili_jct = cookie_map.get("bili_jct", "")
                dedeuserid = cookie_map.get("dedeuserid", "")

                if not sessdata:
                    self._qr_key = ""
                    return {
                        "status": "error",
                        "message": "扫码已确认但未能提取到 SESSDATA，请重试一次",
                    }

                cred = Credential(
                    sessdata=sessdata,
                    bili_jct=bili_jct,
                    buvid3=buvid3 or None,
                    buvid4=buvid4 or None,
                    dedeuserid=dedeuserid or None,
                    ac_time_value=ac_time_value or None,
                )
                self._save_credential(cred)
                self._qr_key = ""
                status = await self.get_login_status()
                return {
                    "status": "done",
                    "message": "登录成功！",
                    "user": status.get("user"),
                }
        except Exception as exc:
            logger.exception("轮询二维码状态失败")
            return {"status": "error", "message": f"检查扫码状态失败: {exc}"}

    async def fetch_up_info(self, uid: int) -> dict[str, Any]:
        u = user.User(uid=uid, credential=self._credential)
        info = await u.get_user_info()
        return {
            "uid": uid,
            "name": info.get("name", f"UID:{uid}"),
            "face": info.get("face", ""),
            "sign": info.get("sign", ""),
        }

    async def fetch_user_dynamics(self, uid: int, offset: str = "") -> list[dict[str, Any]]:
        u = user.User(uid=uid, credential=self._credential)
        resp = await u.get_dynamics_new(offset=offset)
        items = resp.get("items") or []
        return items

    async def fetch_opus_detail(self, opus_id: int) -> dict[str, Any]:
        op = opus.Opus(opus_id, credential=self._credential)
        return await op.get_info()

    async def fetch_dynamic_detail(self, dynamic_id: int) -> dict[str, Any]:
        d = dynamic.Dynamic(dynamic_id, credential=self._credential)
        resp = await d.get_info()
        return resp.get("item") or {}

    async def fetch_self_followings(self, pn: int = 1, ps: int = 50) -> dict[str, Any]:
        if not self._credential or not self._credential.sessdata:
            raise ValueError("尚未登录 B站账号")

        uid = 0
        if self._credential.dedeuserid and str(self._credential.dedeuserid).isdigit():
            uid = int(self._credential.dedeuserid)
        else:
            info = await user.get_self_info(self._credential)
            uid = int(info.get("mid") or 0)

        if uid <= 0:
            raise ValueError("无法获取当前登录账号 UID")

        u = user.User(uid=uid, credential=self._credential)
        resp = await u.get_followings(pn=pn, ps=min(50, max(1, ps)))
        raw_list = resp.get("list") or []
        total = int(resp.get("total") or len(raw_list))
        items = [
            {
                "uid": int(x.get("mid") or 0),
                "name": str(x.get("uname") or ""),
                "face": str(x.get("face") or ""),
                "sign": str(x.get("sign") or ""),
            }
            for x in raw_list
            if x.get("mid")
        ]
        return {"items": items, "total": total, "pn": pn, "ps": min(50, max(1, ps))}


bili_service = BiliService()
