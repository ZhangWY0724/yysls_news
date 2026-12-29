from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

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
    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    mode: Literal["forward_ws", "reverse_ws"] = "forward_ws"
    ws_url: str = "ws://127.0.0.1:3001"
    http_url: str = ""
    access_token: str = ""
    command_prefix: str = "/"
    require_group_whitelist: bool = True  # 默认必须添加群白名单后才监听群聊
    allowed_groups: list[int] = Field(default_factory=list)
    send_interval_sec: float = Field(default=2.0, ge=0.5, le=15.0)


class AssistantConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cache_ttl_minutes: int = Field(default=30, ge=1, le=180)
    onebot: OneBotConfig = Field(default_factory=OneBotConfig)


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
