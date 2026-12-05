from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
RENDERS_DIR = DATA_DIR / "renders"

CONFIG_FILE = DATA_DIR / "config.json"
CREDENTIAL_FILE = DATA_DIR / "credential.json"
RECORDS_FILE = DATA_DIR / "records.json"
# 兼容旧版文件（自动迁移用）
LEGACY_HISTORY_FILE = DATA_DIR / "history.json"


def ensure_data_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)


class TargetUp(BaseModel):
    uid: int
    name: str = ""
    face: str = ""
    enabled: bool = True
    include_forward: bool = True


class WebhookConfig(BaseModel):
    enabled: bool = False
    url: str = ""
    mode: Literal["json", "multipart"] = "json"
    timeout: int = 15
    headers: dict[str, str] = Field(default_factory=dict)


class QQBotBinding(BaseModel):
    id: str  # 唯一标识，格式 "{target_type}:{openid}"
    target_type: Literal["group", "c2c"]
    openid: str
    name: str = ""
    enabled: bool = True
    bound_at: str = ""


class QQBotConfig(BaseModel):
    enabled: bool = False
    app_id: str = ""
    client_secret: str = ""
    sandbox: bool = False
    auto_connect: bool = True
    bindings: list[QQBotBinding] = Field(default_factory=list)


class SnowLumaTarget(BaseModel):
    id: str  # 唯一标识，格式 "group:123456" 或 "private:123456"
    target_type: Literal["group", "private"] = "group"
    target_id: int
    name: str = ""
    enabled: bool = True


class SnowLumaConfig(BaseModel):
    enabled: bool = False
    mode: Literal["forward_ws", "reverse_ws"] = "forward_ws"
    ws_url: str = "ws://127.0.0.1:3001"
    http_url: str = ""
    access_token: str = ""
    auto_connect: bool = True
    send_interval_sec: float = Field(default=2.0, ge=0.5, le=15.0)
    include_text: bool = True  # 推送动态拼图时附带作者摘要与原链接
    targets: list[SnowLumaTarget] = Field(default_factory=list)


class AppConfig(BaseModel):
    poll_interval: int = Field(default=60, ge=10, le=3600)
    monitor_enabled: bool = False
    skip_initial_push: bool = True
    max_records: int = 500
    targets: list[TargetUp] = Field(default_factory=list)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    qqbot: QQBotConfig = Field(default_factory=QQBotConfig)
    snowluma: SnowLumaConfig = Field(default_factory=SnowLumaConfig)


RecordStatus = Literal["baseline", "detected", "pushed", "push_failed", "ignored"]


class DynamicRecord(BaseModel):
    """统一的已识别动态记录与防重基线模型"""

    dynamic_id: str
    uid: int
    author_name: str
    dynamic_type: str = ""
    type_label: str = "动态"
    pub_time: str = ""
    pub_ts: int = 0
    summary: str = ""
    dynamic_url: str = ""
    status: RecordStatus = "baseline"
    image_filename: str = ""
    recorded_at: str = ""
    push_message: str = ""


class StorageManager:
    """线程安全的本地 JSON 配置、凭据与动态基线记录存储"""

    def __init__(self) -> None:
        ensure_data_dirs()
        self._lock = threading.RLock()
        self._migrate_legacy_history_if_needed()

    def _migrate_legacy_history_if_needed(self) -> None:
        if RECORDS_FILE.exists() or not LEGACY_HISTORY_FILE.exists():
            return
        try:
            raw = json.loads(LEGACY_HISTORY_FILE.read_text(encoding="utf-8"))
            migrated: list[DynamicRecord] = []
            for item in raw:
                pushed = bool(item.get("pushed"))
                migrated.append(
                    DynamicRecord(
                        dynamic_id=str(item.get("dynamic_id") or ""),
                        uid=int(item.get("uid") or 0),
                        author_name=str(item.get("author_name") or ""),
                        dynamic_type=str(item.get("dynamic_type") or ""),
                        type_label="动态",
                        pub_time=str(item.get("pub_time") or ""),
                        pub_ts=0,
                        summary=str(item.get("summary") or ""),
                        dynamic_url=str(item.get("dynamic_url") or ""),
                        status="pushed" if pushed else "detected",
                        image_filename=str(item.get("image_filename") or ""),
                        recorded_at=str(item.get("created_at") or ""),
                        push_message=str(item.get("push_message") or ""),
                    )
                )
            if migrated:
                self.save_records(migrated)
        except Exception:
            pass

    def load_config(self) -> AppConfig:
        with self._lock:
            if not CONFIG_FILE.exists():
                cfg = AppConfig()
                self.save_config(cfg)
                return cfg
            try:
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                return AppConfig.model_validate(data)
            except Exception:
                return AppConfig()

    def save_config(self, config: AppConfig) -> None:
        with self._lock:
            ensure_data_dirs()
            CONFIG_FILE.write_text(
                json.dumps(config.model_dump(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

    def load_credential_dict(self) -> dict[str, Any] | None:
        with self._lock:
            if not CREDENTIAL_FILE.exists():
                return None
            try:
                data = json.loads(CREDENTIAL_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("sessdata"):
                    return data
            except Exception:
                return None
            return None

    def save_credential_dict(self, cred_data: dict[str, Any]) -> None:
        with self._lock:
            ensure_data_dirs()
            CREDENTIAL_FILE.write_text(
                json.dumps(cred_data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

    def clear_credential(self) -> None:
        with self._lock:
            if CREDENTIAL_FILE.exists():
                CREDENTIAL_FILE.unlink()

    def load_records(self) -> list[DynamicRecord]:
        with self._lock:
            if not RECORDS_FILE.exists():
                return []
            try:
                raw = json.loads(RECORDS_FILE.read_text(encoding="utf-8"))
                return [DynamicRecord.model_validate(item) for item in raw]
            except Exception:
                return []

    def save_records(self, records: list[DynamicRecord]) -> None:
        with self._lock:
            ensure_data_dirs()
            records_sorted = sorted(
                records,
                key=lambda r: (r.pub_ts, r.recorded_at, r.dynamic_id),
                reverse=True,
            )
            RECORDS_FILE.write_text(
                json.dumps([r.model_dump() for r in records_sorted], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

    def get_record(self, dynamic_id: str) -> DynamicRecord | None:
        with self._lock:
            for r in self.load_records():
                if r.dynamic_id == dynamic_id:
                    return r
            return None

    def upsert_record(self, record: DynamicRecord, max_items: int = 500) -> DynamicRecord:
        with self._lock:
            records = self.load_records()
            records = [r for r in records if r.dynamic_id != record.dynamic_id]
            records.insert(0, record)
            records = sorted(
                records,
                key=lambda r: (r.pub_ts, r.recorded_at, r.dynamic_id),
                reverse=True,
            )[:max_items]
            self.save_records(records)
            return record

    def upsert_many_records(self, new_records: list[DynamicRecord], max_items: int = 500) -> None:
        if not new_records:
            return
        with self._lock:
            by_id = {r.dynamic_id: r for r in self.load_records()}
            for rec in new_records:
                # 已存在的非基线记录不被基线覆盖
                existing = by_id.get(rec.dynamic_id)
                if existing and rec.status == "baseline":
                    continue
                by_id[rec.dynamic_id] = rec
            merged = sorted(
                by_id.values(),
                key=lambda r: (r.pub_ts, r.recorded_at, r.dynamic_id),
                reverse=True,
            )[:max_items]
            self.save_records(merged)

    def update_record(
        self,
        dynamic_id: str,
        *,
        status: RecordStatus | None = None,
        image_filename: str | None = None,
        push_message: str | None = None,
    ) -> DynamicRecord | None:
        with self._lock:
            records = self.load_records()
            updated: DynamicRecord | None = None
            for r in records:
                if r.dynamic_id == dynamic_id:
                    if status is not None:
                        r.status = status
                    if image_filename is not None:
                        r.image_filename = image_filename
                    if push_message is not None:
                        r.push_message = push_message
                    updated = r
                    break
            if updated is not None:
                self.save_records(records)
            return updated

    def delete_record(self, dynamic_id: str) -> bool:
        with self._lock:
            records = self.load_records()
            next_records = [r for r in records if r.dynamic_id != dynamic_id]
            if len(next_records) == len(records):
                return False
            self.save_records(next_records)
            return True

    def clear_records(self, uid: int | None = None) -> int:
        with self._lock:
            records = self.load_records()
            if uid is None:
                count = len(records)
                self.save_records([])
                return count
            next_records = [r for r in records if r.uid != uid]
            removed = len(records) - len(next_records)
            self.save_records(next_records)
            return removed

    def get_seen_ids_by_uid(self, uid: int) -> set[str]:
        with self._lock:
            return {r.dynamic_id for r in self.load_records() if r.uid == uid and r.dynamic_id}

    def count_records_by_uid(self) -> dict[int, int]:
        with self._lock:
            counts: dict[int, int] = {}
            for r in self.load_records():
                counts[r.uid] = counts.get(r.uid, 0) + 1
            return counts


storage = StorageManager()
