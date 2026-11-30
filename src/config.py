#!/usr/bin/env python3
"""Configuration loading and validation for chat-relay."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "chat-relay" / "config.json"

DEFAULT_CONFIG_DICT: dict[str, Any] = {
    "apps": {
        "wechat": {
            "wm_classes": ["wechat", "weixin"],
            "max_chars": 1800,
            "max_bytes": 4000,
        },
        "qq": {
            "wm_classes": ["qq", "linuxqq"],
            "max_chars": 2500,
            "max_bytes": 7500,
        },
    },
    "send_key": "enter",
    "relay_delay_ms": 150,
    "queue_timeout_sec": 180,
    "restore_clipboard": True,
    "notify": True,
    "manual_split_hotkey": "ctrl+shift+return",
}


@dataclass(frozen=True)
class AppProfile:
    """Message length limits and WM_CLASS matching rules for one chat client."""

    name: str
    wm_classes: tuple[str, ...]
    max_chars: int
    max_bytes: int

    def matches(self, window_classes: tuple[str, str] | list[str]) -> bool:
        """Return True if either res_name or res_class matches exactly (case-insensitive)."""
        normalized_targets = {c.lower() for c in self.wm_classes if c}
        for item in window_classes:
            if item and item.lower() in normalized_targets:
                return True
        return False


@dataclass(frozen=True)
class RelayConfig:
    """Validated runtime configuration for chat-relay."""

    apps: tuple[AppProfile, ...]
    send_key: str
    relay_delay_ms: int
    queue_timeout_sec: int
    restore_clipboard: bool
    notify: bool
    manual_split_hotkey: str
    config_path: Path

    def match_window(self, window_classes: tuple[str, str] | list[str]) -> AppProfile | None:
        """Return the matching AppProfile for the given X11 WM_CLASS pair, or None."""
        for profile in self.apps:
            if profile.matches(window_classes):
                return profile
        return None


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def parse_extra_class(spec: str) -> AppProfile:
    """Parse `--extra-class ClassName:max_chars:max_bytes` into an AppProfile."""
    parts = spec.split(":")
    if len(parts) != 3 or not parts[0].strip():
        raise ValueError(
            f"Invalid --extra-class '{spec}', expected ClassName:max_chars:max_bytes"
        )
    cls_name = parts[0].strip()
    max_chars = int(parts[1])
    max_bytes = int(parts[2])
    if max_chars < 1 or max_bytes < 1:
        raise ValueError("max_chars and max_bytes must be >= 1")
    return AppProfile(
        name=f"extra:{cls_name.lower()}",
        wm_classes=(cls_name.lower(),),
        max_chars=max_chars,
        max_bytes=max_bytes,
    )


def load_config(
    config_path: Path | None = None,
    *,
    create_if_missing: bool = True,
    extra_classes: list[str] | None = None,
    no_notify: bool = False,
    relay_delay_ms_override: int | None = None,
) -> RelayConfig:
    """Load config.json, auto-creating defaults if missing, and merge CLI overrides."""
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    raw_user: dict[str, Any] = {}

    if path.exists():
        text = path.read_text(encoding="utf-8")
        loaded = json.loads(text)
        if not isinstance(loaded, dict):
            raise ValueError(f"Config file {path} must contain a JSON object")
        raw_user = loaded
    elif create_if_missing:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(DEFAULT_CONFIG_DICT, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    merged = _deep_merge(DEFAULT_CONFIG_DICT, raw_user)

    apps_raw = merged.get("apps", {})
    if not isinstance(apps_raw, dict):
        raise ValueError("Config field 'apps' must be an object")

    profiles: list[AppProfile] = []
    for app_name, app_cfg in apps_raw.items():
        if not isinstance(app_cfg, dict):
            continue
        wm_classes = tuple(
            str(c).strip().lower()
            for c in app_cfg.get("wm_classes", [])
            if str(c).strip()
        )
        max_chars = max(1, int(app_cfg.get("max_chars", 1800)))
        max_bytes = max(1, int(app_cfg.get("max_bytes", 4000)))
        if wm_classes:
            profiles.append(
                AppProfile(
                    name=str(app_name),
                    wm_classes=wm_classes,
                    max_chars=max_chars,
                    max_bytes=max_bytes,
                )
            )

    if extra_classes:
        for spec in extra_classes:
            profiles.append(parse_extra_class(spec))

    send_key = str(merged.get("send_key", "enter")).strip().lower()
    if send_key not in {"enter", "ctrl+enter"}:
        send_key = "enter"

    relay_delay_ms = max(20, int(merged.get("relay_delay_ms", 150)))
    if relay_delay_ms_override is not None:
        relay_delay_ms = max(20, int(relay_delay_ms_override))

    queue_timeout_sec = max(5, int(merged.get("queue_timeout_sec", 180)))
    restore_clipboard = bool(merged.get("restore_clipboard", True))
    notify = False if no_notify else bool(merged.get("notify", True))
    manual_split_hotkey = str(
        merged.get("manual_split_hotkey", "ctrl+shift+return")
    ).strip().lower()

    return RelayConfig(
        apps=tuple(profiles),
        send_key=send_key,
        relay_delay_ms=relay_delay_ms,
        queue_timeout_sec=queue_timeout_sec,
        restore_clipboard=restore_clipboard,
        notify=notify,
        manual_split_hotkey=manual_split_hotkey,
        config_path=path,
    )
