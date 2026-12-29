from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from app.config import DB_FILE, ensure_dirs


@dataclass
class UserBinding:
    qq_id: int
    access_token: str
    role_id: str = ""
    role_name: str = ""
    role_avatar: str = ""
    auth_id: str = ""
    server_id: str = ""
    token_exp_ts: int = 0
    token_expires_at: str = ""
    remind_enabled: bool = True
    notify_mode: str = "private"  # "private" | "group"
    notify_group_id: int = 0
    xinli_reminded: bool = False
    tili_reminded: bool = False
    token_reminded: bool = False
    last_xinli: int = 0
    last_tili: int = 0
    last_sync_at: str = ""
    bound_at: str = ""
    updated_at: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        d = asdict(self)
        tok = d.pop("access_token", "")
        d["token_masked"] = (tok[:12] + "..." + tok[-8:]) if len(tok) > 24 else ("***" if tok else "")
        return d


@dataclass
class DashenBinding:
    """网易大神独立扫码绑定记录（仅用于 PVE 侠境/试剑战报，与小程序绑定严格隔离）"""

    qq_id: int
    uid: str
    ds_nick: str = ""
    role_id: str = ""
    role_name: str = ""
    role_avatar: str = ""
    server_id: str = ""
    device_id: str = ""
    cookies_json: str = "[]"
    report_token: str = ""
    report_dts: str = ""
    report_token_at: float = 0.0
    bound_at: str = ""
    updated_at: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("cookies_json", None)
        tok = d.pop("report_token", "")
        d["report_token_masked"] = (tok[:8] + "..." + tok[-4:]) if len(tok) > 14 else ("***" if tok else "")
        return d


class Database:
    """线程安全 SQLite 存储：用户一 QQ 一号绑定、提醒状态机、30 分钟接口缓存"""

    def __init__(self) -> None:
        ensure_dirs()
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(DB_FILE), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bindings (
                    qq_id INTEGER PRIMARY KEY,
                    access_token TEXT NOT NULL,
                    role_id TEXT DEFAULT '',
                    role_name TEXT DEFAULT '',
                    role_avatar TEXT DEFAULT '',
                    auth_id TEXT DEFAULT '',
                    server_id TEXT DEFAULT '',
                    token_exp_ts INTEGER DEFAULT 0,
                    token_expires_at TEXT DEFAULT '',
                    remind_enabled INTEGER DEFAULT 1,
                    notify_mode TEXT DEFAULT 'private',
                    notify_group_id INTEGER DEFAULT 0,
                    xinli_reminded INTEGER DEFAULT 0,
                    tili_reminded INTEGER DEFAULT 0,
                    token_reminded INTEGER DEFAULT 0,
                    last_xinli INTEGER DEFAULT 0,
                    last_tili INTEGER DEFAULT 0,
                    last_sync_at TEXT DEFAULT '',
                    bound_at TEXT DEFAULT '',
                    updated_at TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS role_cache (
                    qq_id INTEGER NOT NULL,
                    endpoint TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    fetched_at REAL NOT NULL,
                    PRIMARY KEY (qq_id, endpoint)
                );

                CREATE TABLE IF NOT EXISTS dashen_bindings (
                    qq_id INTEGER PRIMARY KEY,
                    uid TEXT NOT NULL,
                    ds_nick TEXT DEFAULT '',
                    role_id TEXT DEFAULT '',
                    role_name TEXT DEFAULT '',
                    role_avatar TEXT DEFAULT '',
                    server_id TEXT DEFAULT '',
                    device_id TEXT DEFAULT '',
                    cookies_json TEXT NOT NULL DEFAULT '[]',
                    report_token TEXT DEFAULT '',
                    report_dts TEXT DEFAULT '',
                    report_token_at REAL DEFAULT 0.0,
                    bound_at TEXT DEFAULT '',
                    updated_at TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS user_profile_cache (
                    qq_id INTEGER PRIMARY KEY,
                    -- 小程序渠道专属字段（仅由小程序接口与毕业率计算写入，仅在小程序解绑时清理）
                    role_id TEXT DEFAULT '',
                    role_name TEXT DEFAULT '',
                    role_avatar TEXT DEFAULT '',
                    school_name TEXT DEFAULT '',
                    club_name TEXT DEFAULT '',
                    liupai_label TEXT DEFAULT '',
                    icon1_url TEXT DEFAULT '',
                    icon2_url TEXT DEFAULT '',
                    goose_raw INTEGER DEFAULT 0,
                    fashion_score INTEGER DEFAULT 0,
                    fashion_name TEXT DEFAULT '',
                    explore_score INTEGER DEFAULT 0,
                    grad_pct REAL DEFAULT -1.0,
                    grad_adps REAL DEFAULT 0.0,
                    grad_grade TEXT DEFAULT '',
                    grad_liupai TEXT DEFAULT '',
                    grad_model_ver TEXT DEFAULT '',
                    grad_source_ts REAL DEFAULT 0.0,
                    regional_updated_at REAL DEFAULT 0.0,
                    -- 网易大神渠道专属字段（仅由大神累充接口写入，仅在大神解绑时清理）
                    ds_role_id TEXT DEFAULT '',
                    ds_role_name TEXT DEFAULT '',
                    ds_role_avatar TEXT DEFAULT '',
                    recharge_amount REAL DEFAULT -1.0,
                    recharge_updated_at REAL DEFAULT 0.0,
                    -- 公共更新时间戳
                    updated_at REAL DEFAULT 0.0
                );
                """
            )
            # 存量老库自动无损补充 grad_adps 列
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(user_profile_cache)").fetchall()}
            if "grad_adps" not in cols:
                conn.execute("ALTER TABLE user_profile_cache ADD COLUMN grad_adps REAL DEFAULT 0.0")

    @staticmethod
    def _row_to_binding(row: sqlite3.Row) -> UserBinding:
        return UserBinding(
            qq_id=int(row["qq_id"]),
            access_token=str(row["access_token"]),
            role_id=str(row["role_id"] or ""),
            role_name=str(row["role_name"] or ""),
            role_avatar=str(row["role_avatar"] or ""),
            auth_id=str(row["auth_id"] or ""),
            server_id=str(row["server_id"] or ""),
            token_exp_ts=int(row["token_exp_ts"] or 0),
            token_expires_at=str(row["token_expires_at"] or ""),
            remind_enabled=bool(row["remind_enabled"]),
            notify_mode=str(row["notify_mode"] or "private"),
            notify_group_id=int(row["notify_group_id"] or 0),
            xinli_reminded=bool(row["xinli_reminded"]),
            tili_reminded=bool(row["tili_reminded"]),
            token_reminded=bool(row["token_reminded"]),
            last_xinli=int(row["last_xinli"] or 0),
            last_tili=int(row["last_tili"] or 0),
            last_sync_at=str(row["last_sync_at"] or ""),
            bound_at=str(row["bound_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def get_binding(self, qq_id: int) -> UserBinding | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM bindings WHERE qq_id = ?", (qq_id,)).fetchone()
            return self._row_to_binding(row) if row else None

    def list_bindings(self) -> list[UserBinding]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM bindings ORDER BY updated_at DESC").fetchall()
            return [self._row_to_binding(r) for r in rows]

    def upsert_binding(self, b: UserBinding) -> UserBinding:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        existing = self.get_binding(b.qq_id)
        if not b.bound_at:
            b.bound_at = existing.bound_at if existing and existing.bound_at else now
        b.updated_at = now
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bindings (
                    qq_id, access_token, role_id, role_name, role_avatar, auth_id, server_id,
                    token_exp_ts, token_expires_at, remind_enabled, notify_mode, notify_group_id,
                    xinli_reminded, tili_reminded, token_reminded, last_xinli, last_tili,
                    last_sync_at, bound_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qq_id) DO UPDATE SET
                    access_token=excluded.access_token,
                    role_id=excluded.role_id,
                    role_name=excluded.role_name,
                    role_avatar=excluded.role_avatar,
                    auth_id=excluded.auth_id,
                    server_id=excluded.server_id,
                    token_exp_ts=excluded.token_exp_ts,
                    token_expires_at=excluded.token_expires_at,
                    remind_enabled=excluded.remind_enabled,
                    notify_mode=excluded.notify_mode,
                    notify_group_id=excluded.notify_group_id,
                    xinli_reminded=excluded.xinli_reminded,
                    tili_reminded=excluded.tili_reminded,
                    token_reminded=excluded.token_reminded,
                    last_xinli=excluded.last_xinli,
                    last_tili=excluded.last_tili,
                    last_sync_at=excluded.last_sync_at,
                    updated_at=excluded.updated_at
                """,
                (
                    b.qq_id,
                    b.access_token,
                    b.role_id,
                    b.role_name,
                    b.role_avatar,
                    b.auth_id,
                    b.server_id,
                    b.token_exp_ts,
                    b.token_expires_at,
                    int(b.remind_enabled),
                    b.notify_mode,
                    b.notify_group_id,
                    int(b.xinli_reminded),
                    int(b.tili_reminded),
                    int(b.token_reminded),
                    b.last_xinli,
                    b.last_tili,
                    b.last_sync_at,
                    b.bound_at,
                    b.updated_at,
                ),
            )
        return b

    def update_binding_fields(self, qq_id: int, **kwargs: Any) -> UserBinding | None:
        b = self.get_binding(qq_id)
        if b is None:
            return None
        for k, v in kwargs.items():
            if hasattr(b, k) and v is not None:
                setattr(b, k, v)
        return self.upsert_binding(b)

    def delete_binding(self, qq_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM bindings WHERE qq_id = ?", (qq_id,))
            # 仅清理小程序侧缓存，不影响独立的网易大神 ds_* 缓存与公共画像中的大神字段
            conn.execute("DELETE FROM role_cache WHERE qq_id = ? AND endpoint NOT LIKE 'ds_%'", (qq_id,))
            self._clear_profile_mini_locked(conn, qq_id)
            return cur.rowcount > 0

    # ==================== 网易大神独立绑定存储 ====================

    @staticmethod
    def _row_to_dashen_binding(row: sqlite3.Row) -> DashenBinding:
        return DashenBinding(
            qq_id=int(row["qq_id"]),
            uid=str(row["uid"] or ""),
            ds_nick=str(row["ds_nick"] or ""),
            role_id=str(row["role_id"] or ""),
            role_name=str(row["role_name"] or ""),
            role_avatar=str(row["role_avatar"] or ""),
            server_id=str(row["server_id"] or ""),
            device_id=str(row["device_id"] or ""),
            cookies_json=str(row["cookies_json"] or "[]"),
            report_token=str(row["report_token"] or ""),
            report_dts=str(row["report_dts"] or ""),
            report_token_at=float(row["report_token_at"] or 0.0),
            bound_at=str(row["bound_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def get_dashen_binding(self, qq_id: int) -> DashenBinding | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM dashen_bindings WHERE qq_id = ?", (qq_id,)).fetchone()
            return self._row_to_dashen_binding(row) if row else None

    def list_dashen_bindings(self) -> list[DashenBinding]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM dashen_bindings ORDER BY updated_at DESC").fetchall()
            return [self._row_to_dashen_binding(r) for r in rows]

    def upsert_dashen_binding(self, b: DashenBinding) -> DashenBinding:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        existing = self.get_dashen_binding(b.qq_id)
        if not b.bound_at:
            b.bound_at = existing.bound_at if existing and existing.bound_at else now
        b.updated_at = now
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO dashen_bindings (
                    qq_id, uid, ds_nick, role_id, role_name, role_avatar, server_id,
                    device_id, cookies_json, report_token, report_dts, report_token_at,
                    bound_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qq_id) DO UPDATE SET
                    uid=excluded.uid,
                    ds_nick=excluded.ds_nick,
                    role_id=excluded.role_id,
                    role_name=excluded.role_name,
                    role_avatar=excluded.role_avatar,
                    server_id=excluded.server_id,
                    device_id=excluded.device_id,
                    cookies_json=excluded.cookies_json,
                    report_token=excluded.report_token,
                    report_dts=excluded.report_dts,
                    report_token_at=excluded.report_token_at,
                    updated_at=excluded.updated_at
                """,
                (
                    b.qq_id,
                    b.uid,
                    b.ds_nick,
                    b.role_id,
                    b.role_name,
                    b.role_avatar,
                    b.server_id,
                    b.device_id,
                    b.cookies_json,
                    b.report_token,
                    b.report_dts,
                    b.report_token_at,
                    b.bound_at,
                    b.updated_at,
                ),
            )
        return b

    def update_dashen_binding_fields(self, qq_id: int, **kwargs: Any) -> DashenBinding | None:
        b = self.get_dashen_binding(qq_id)
        if b is None:
            return None
        for k, v in kwargs.items():
            if hasattr(b, k) and v is not None:
                setattr(b, k, v)
        return self.upsert_dashen_binding(b)

    def delete_dashen_binding(self, qq_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM dashen_bindings WHERE qq_id = ?", (qq_id,))
            conn.execute("DELETE FROM role_cache WHERE qq_id = ? AND endpoint LIKE 'ds_%'", (qq_id,))
            self._clear_profile_dashen_locked(conn, qq_id)
            self._clear_profile_mini_locked(conn, qq_id)
            return cur.rowcount > 0

    def clear_dashen_cache(self, qq_id: int | None = None) -> None:
        with self._lock, self._connect() as conn:
            if qq_id is None:
                conn.execute("DELETE FROM role_cache WHERE endpoint LIKE 'ds_%'")
            else:
                conn.execute("DELETE FROM role_cache WHERE qq_id = ? AND endpoint LIKE 'ds_%'", (qq_id,))

    def get_cache(self, qq_id: int, endpoint: str, ttl_seconds: int) -> tuple[dict[str, Any] | None, float]:
        """返回 (cached_data, fetched_at_ts)，未命中或过期返回 (None, 0.0)"""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json, fetched_at FROM role_cache WHERE qq_id = ? AND endpoint = ?",
                (qq_id, endpoint),
            ).fetchone()
            if not row:
                return None, 0.0
            fetched_at = float(row["fetched_at"])
            if time.time() - fetched_at > ttl_seconds:
                return None, fetched_at
            try:
                return json.loads(row["payload_json"]), fetched_at
            except Exception:
                return None, 0.0

    def set_cache(self, qq_id: int, endpoint: str, payload: dict[str, Any]) -> float:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO role_cache (qq_id, endpoint, payload_json, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(qq_id, endpoint) DO UPDATE SET
                    payload_json=excluded.payload_json,
                    fetched_at=excluded.fetched_at
                """,
                (qq_id, endpoint, json.dumps(payload, ensure_ascii=False), now),
            )
        return now

    def clear_cache(self, qq_id: int | None = None) -> None:
        with self._lock, self._connect() as conn:
            if qq_id is None:
                conn.execute("DELETE FROM role_cache")
            else:
                conn.execute("DELETE FROM role_cache WHERE qq_id = ?", (qq_id,))

    def list_latest_regional_snapshots(self) -> list[tuple[UserBinding, dict[str, Any], float]]:
        """读取所有已绑定用户本地最近缓存的 regional_data 快照（不校验 TTL，避免排行触发批量请求）"""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT b.*, c.payload_json, c.fetched_at
                FROM bindings b
                LEFT JOIN role_cache c
                  ON b.qq_id = c.qq_id AND c.endpoint = 'regional_data'
                """
            ).fetchall()
            result: list[tuple[UserBinding, dict[str, Any], float]] = []
            for r in rows:
                binding = self._row_to_binding(r)
                payload: dict[str, Any] = {}
                fetched_at = float(r["fetched_at"] or 0.0)
                if r["payload_json"]:
                    try:
                        parsed = json.loads(r["payload_json"])
                        if isinstance(parsed, dict):
                            payload = parsed
                    except Exception:
                        payload = {}
                result.append((binding, payload, fetched_at))
            return result

    def list_latest_dashen_role_snapshots(self) -> list[tuple[DashenBinding, dict[str, Any], float]]:
        """读取所有网易大神绑定用户本地最近缓存的 ds_role_bundle 快照（不校验 TTL，不触发上游请求）"""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT d.*, c.payload_json, c.fetched_at
                FROM dashen_bindings d
                LEFT JOIN role_cache c
                  ON d.qq_id = c.qq_id AND c.endpoint = 'ds_role_bundle'
                """
            ).fetchall()
            result: list[tuple[DashenBinding, dict[str, Any], float]] = []
            for r in rows:
                ds_binding = self._row_to_dashen_binding(r)
                payload: dict[str, Any] = {}
                fetched_at = float(r["fetched_at"] or 0.0)
                if r["payload_json"]:
                    try:
                        parsed = json.loads(r["payload_json"])
                        if isinstance(parsed, dict):
                            payload = parsed
                    except Exception:
                        payload = {}
                result.append((ds_binding, payload, fetched_at))
            return result

    def list_latest_recharge_snapshots(self) -> list[tuple[DashenBinding, dict[str, Any], float]]:
        """读取所有网易大神绑定用户本地最近缓存的 ds_recharge 快照（不校验 TTL，不触发上游请求）"""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT d.*, c.payload_json, c.fetched_at
                FROM dashen_bindings d
                LEFT JOIN role_cache c
                  ON d.qq_id = c.qq_id AND c.endpoint = 'ds_recharge'
                """
            ).fetchall()
            result: list[tuple[DashenBinding, dict[str, Any], float]] = []
            for r in rows:
                ds_binding = self._row_to_dashen_binding(r)
                payload: dict[str, Any] = {}
                fetched_at = float(r["fetched_at"] or 0.0)
                if r["payload_json"]:
                    try:
                        parsed = json.loads(r["payload_json"])
                        if isinstance(parsed, dict):
                            payload = parsed
                    except Exception:
                        payload = {}
                result.append((ds_binding, payload, fetched_at))
            return result

    # ==================== 双渠道隔离公共画像缓存 ====================

    @staticmethod
    def _clear_profile_mini_locked(conn: sqlite3.Connection, qq_id: int) -> None:
        now = time.time()
        conn.execute(
            """
            UPDATE user_profile_cache SET
                role_id='', role_name='', role_avatar='',
                school_name='', club_name='', liupai_label='',
                icon1_url='', icon2_url='',
                goose_raw=0, fashion_score=0, fashion_name='', explore_score=0,
                grad_pct=-1.0, grad_adps=0.0, grad_grade='', grad_liupai='', grad_model_ver='', grad_source_ts=0.0,
                regional_updated_at=0.0, updated_at=?
            WHERE qq_id=?
            """,
            (now, qq_id),
        )
        conn.execute(
            "DELETE FROM user_profile_cache WHERE qq_id=? AND regional_updated_at<=0 AND recharge_amount<0 AND ds_role_name=''",
            (qq_id,),
        )

    @staticmethod
    def _clear_profile_dashen_locked(conn: sqlite3.Connection, qq_id: int) -> None:
        now = time.time()
        conn.execute(
            """
            UPDATE user_profile_cache SET
                ds_role_id='', ds_role_name='', ds_role_avatar='',
                recharge_amount=-1.0, recharge_updated_at=0.0, updated_at=?
            WHERE qq_id=?
            """,
            (now, qq_id),
        )
        conn.execute(
            "DELETE FROM user_profile_cache WHERE qq_id=? AND regional_updated_at<=0 AND recharge_amount<0 AND role_name=''",
            (qq_id,),
        )

    def clear_profile_mini(self, qq_id: int) -> None:
        with self._lock, self._connect() as conn:
            self._clear_profile_mini_locked(conn, qq_id)

    def clear_profile_dashen(self, qq_id: int) -> None:
        with self._lock, self._connect() as conn:
            self._clear_profile_dashen_locked(conn, qq_id)

    def upsert_profile_mini(
        self,
        qq_id: int,
        *,
        role_id: str,
        role_name: str,
        role_avatar: str,
        school_name: str,
        club_name: str,
        liupai_label: str,
        icon1_url: str,
        icon2_url: str,
        goose_raw: int,
        fashion_score: int,
        fashion_name: str,
        explore_score: int,
        regional_updated_at: float,
    ) -> None:
        """写入小程序渠道公共画像字段，绝不覆盖网易大神字段。"""
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_profile_cache (
                    qq_id, role_id, role_name, role_avatar,
                    school_name, club_name, liupai_label, icon1_url, icon2_url,
                    goose_raw, fashion_score, fashion_name, explore_score,
                    regional_updated_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qq_id) DO UPDATE SET
                    role_id=excluded.role_id,
                    role_name=excluded.role_name,
                    role_avatar=excluded.role_avatar,
                    school_name=excluded.school_name,
                    club_name=excluded.club_name,
                    liupai_label=excluded.liupai_label,
                    icon1_url=excluded.icon1_url,
                    icon2_url=excluded.icon2_url,
                    goose_raw=excluded.goose_raw,
                    fashion_score=excluded.fashion_score,
                    fashion_name=excluded.fashion_name,
                    explore_score=excluded.explore_score,
                    regional_updated_at=excluded.regional_updated_at,
                    updated_at=excluded.updated_at
                """,
                (
                    int(qq_id),
                    role_id,
                    role_name,
                    role_avatar,
                    school_name,
                    club_name,
                    liupai_label,
                    icon1_url,
                    icon2_url,
                    int(goose_raw),
                    int(fashion_score),
                    fashion_name,
                    int(explore_score),
                    float(regional_updated_at),
                    now,
                ),
            )

    def upsert_profile_graduation(
        self,
        qq_id: int,
        *,
        grad_pct: float,
        grad_adps: float = 0.0,
        grad_grade: str,
        grad_liupai: str,
        grad_model_ver: str,
        grad_source_ts: float,
    ) -> None:
        """写入毕业率与期望 DPS 摘要。"""
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_profile_cache (
                    qq_id, grad_pct, grad_adps, grad_grade, grad_liupai, grad_model_ver, grad_source_ts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qq_id) DO UPDATE SET
                    grad_pct=excluded.grad_pct,
                    grad_adps=excluded.grad_adps,
                    grad_grade=excluded.grad_grade,
                    grad_liupai=excluded.grad_liupai,
                    grad_model_ver=excluded.grad_model_ver,
                    grad_source_ts=excluded.grad_source_ts,
                    updated_at=excluded.updated_at
                """,
                (
                    int(qq_id),
                    float(grad_pct),
                    float(grad_adps),
                    grad_grade,
                    grad_liupai,
                    grad_model_ver,
                    float(grad_source_ts),
                    now,
                ),
            )

    def upsert_profile_dashen_recharge(
        self,
        qq_id: int,
        *,
        ds_role_id: str,
        ds_role_name: str,
        ds_role_avatar: str,
        recharge_amount: float,
        recharge_updated_at: float,
    ) -> None:
        """写入网易大神累充公共画像字段，绝不覆盖小程序字段。"""
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_profile_cache (
                    qq_id, ds_role_id, ds_role_name, ds_role_avatar,
                    recharge_amount, recharge_updated_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qq_id) DO UPDATE SET
                    ds_role_id=excluded.ds_role_id,
                    ds_role_name=excluded.ds_role_name,
                    ds_role_avatar=excluded.ds_role_avatar,
                    recharge_amount=excluded.recharge_amount,
                    recharge_updated_at=excluded.recharge_updated_at,
                    updated_at=excluded.updated_at
                """,
                (
                    int(qq_id),
                    ds_role_id,
                    ds_role_name,
                    ds_role_avatar,
                    float(recharge_amount),
                    float(recharge_updated_at),
                    now,
                ),
            )

    def get_profile_cache(self, qq_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM user_profile_cache WHERE qq_id = ?", (int(qq_id),)).fetchone()
            return dict(row) if row else None

    def list_profile_caches(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM user_profile_cache").fetchall()
            return [dict(r) for r in rows]

    def list_dashen_profile_caches(self) -> list[dict[str, Any]]:
        """仅返回当前有效绑定网易大神的游侠画像，避免老小程序僵尸记录混入五榜。"""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.*
                FROM user_profile_cache p
                INNER JOIN dashen_bindings d ON p.qq_id = d.qq_id
                """
            ).fetchall()
            return [dict(r) for r in rows]


db = Database()
