from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CONFIGS_CACHE_DIR = DATA_DIR / "game_configs"
ICONS_CACHE_DIR = DATA_DIR / "icons"
RENDERS_DIR = DATA_DIR / "renders"

CONFIG_FILE = DATA_DIR / "config.json"
DB_FILE = DATA_DIR / "assistant.db"


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIGS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ICONS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)


class OneBotConfig(BaseModel):
    enabled: bool = True
    mode: Literal["forward_ws", "reverse_ws"] = "forward_ws"
    ws_url: str = "ws://127.0.0.1:3001"
    http_url: str = ""
    access_token: str = ""
    command_prefix: str = "/"
    require_group_whitelist: bool = True  # 默认必须添加群白名单后才监听群聊
    allowed_groups: list[int] = Field(default_factory=list)
    send_interval_sec: float = Field(default=2.0, ge=0.5, le=15.0)
    token_tool_download_hint: str = ""  # 可选：群文件或网盘下载说明/链接，会展示在 /教程 中


class ReminderConfig(BaseModel):
    enabled: bool = True
    poll_interval_minutes: int = Field(default=30, ge=5, le=240)       # 随机巡检最小间隔（分钟）
    poll_interval_max_minutes: int = Field(default=60, ge=5, le=360)   # 随机巡检最大间隔（分钟）
    xinli_threshold: int = Field(default=540, ge=100, le=600)
    tili_threshold: int = Field(default=2200, ge=200, le=2500)
    xinli_minutes_per_point: float = Field(default=9.0, ge=1.0, le=60.0)
    tili_daily_recover: int = Field(default=450, ge=50, le=2500)
    tili_reset_hour: int = Field(default=5, ge=0, le=23)
    tili_minutes_per_point: float = Field(default=3.2, ge=0.5, le=60.0)  # 兼容旧配置字段
    token_expire_warn_days: int = Field(default=3, ge=1, le=30)
    quiet_start_hour: int = Field(default=0, ge=0, le=23)
    quiet_end_hour: int = Field(default=7, ge=0, le=23)
    quiet_enabled: bool = True


class AssistantConfig(BaseModel):
    cache_ttl_minutes: int = Field(default=30, ge=1, le=180)
    onebot: OneBotConfig = Field(default_factory=OneBotConfig)
    reminder: ReminderConfig = Field(default_factory=ReminderConfig)


class ConfigStore:
    def __init__(self) -> None:
        ensure_dirs()
        self._lock = threading.RLock()

    def load(self) -> AssistantConfig:
        with self._lock:
            if not CONFIG_FILE.exists():
                cfg = AssistantConfig()
                self.save(cfg)
                return cfg
            try:
                raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                return AssistantConfig.model_validate(raw)
            except Exception:
                return AssistantConfig()

    def save(self, cfg: AssistantConfig) -> None:
        with self._lock:
            ensure_dirs()
            CONFIG_FILE.write_text(
                json.dumps(cfg.model_dump(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )


config_store = ConfigStore()
