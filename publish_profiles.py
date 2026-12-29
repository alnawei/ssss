"""Multi-version publish profile loader, validator, and Telegram inline keyboard builder."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import ConfigError, parse_bool, parse_chat_id

ChatTarget = Union[int, str]

_ALLOWED_BUTTON_SCHEMES = frozenset({"http", "https", "tg"})


@dataclass(frozen=True)
class PublishButton:
    text: str
    url: str


@dataclass(frozen=True)
class PublishProfile:
    id: str
    name: str
    channel_id: ChatTarget
    enabled: bool = True
    filename_prefix: str = "nodes"
    caption_title: str = "「自动订阅更新」"
    include_stats: bool = True
    caption_header: str = ""
    caption_footer: str = ""
    caption_template: str = ""
    buttons: Tuple[Tuple[PublishButton, ...], ...] = ()
    source_file: str = ""

    @classmethod
    def default_for_channel(cls, channel_id: ChatTarget) -> "PublishProfile":
        return cls(
            id="default",
            name="默认发布频道",
            channel_id=channel_id,
            enabled=True,
            filename_prefix="nodes",
            caption_title="「自动订阅更新」",
            include_stats=True,
            caption_header="",
            caption_footer="",
            caption_template="",
            buttons=(),
            source_file="",
        )


def _validate_button_url(raw_url: Any, *, source_name: str) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ConfigError(f"发布配置 {source_name} 存在空的按钮 url")
    url = raw_url.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ConfigError(f"发布配置 {source_name} 的按钮 url 包含非法空白或控制字符: {url!r}")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ConfigError(f"发布配置 {source_name} 的按钮 url 格式无效: {url!r}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_BUTTON_SCHEMES:
        raise ConfigError(
            f"发布配置 {source_name} 的按钮 url 仅支持 http/https/tg 协议: {url!r}"
        )
    if scheme in {"http", "https"} and not parsed.hostname:
        raise ConfigError(f"发布配置 {source_name} 的按钮 url 缺少主机名: {url!r}")
    if scheme == "tg" and not (parsed.netloc or parsed.path):
        raise ConfigError(f"发布配置 {source_name} 的 tg:// 按钮 url 不完整: {url!r}")
    return url


def _parse_button_item(item: Any, *, source_name: str) -> PublishButton:
    if not isinstance(item, dict):
        raise ConfigError(f"发布配置 {source_name} 的按钮项必须是对象 {{\"text\": ..., \"url\": ...}}")
    raw_text = item.get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ConfigError(f"发布配置 {source_name} 存在空的按钮 text")
    url = _validate_button_url(item.get("url"), source_name=source_name)
    return PublishButton(text=raw_text.strip(), url=url)


def _parse_buttons(raw_buttons: Any, *, source_name: str) -> Tuple[Tuple[PublishButton, ...], ...]:
    if raw_buttons is None:
        return ()
    if not isinstance(raw_buttons, list):
        raise ConfigError(f"发布配置 {source_name} 的 buttons 字段必须是数组")
    if not raw_buttons:
        return ()

    rows: List[Tuple[PublishButton, ...]] = []
    # Support both 2D row/column arrays ([[btn1, btn2], [btn3]]) and 1D arrays ([btn1, btn2]).
    if all(isinstance(elem, dict) for elem in raw_buttons):
        for elem in raw_buttons:
            rows.append((_parse_button_item(elem, source_name=source_name),))
        return tuple(rows)

    for row in raw_buttons:
        if not isinstance(row, list):
            raise ConfigError(
                f"发布配置 {source_name} 的 buttons 必须统一为二维数组或一维按钮对象数组"
            )
        if not row:
            continue
        parsed_row = tuple(_parse_button_item(elem, source_name=source_name) for elem in row)
        rows.append(parsed_row)
    return tuple(rows)


def _parse_str_field(data: dict[str, Any], key: str, default: str, *, source_name: str) -> str:
    value = data.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ConfigError(f"发布配置 {source_name} 的字段 {key} 必须是字符串")
    return value


def _parse_profile_file(path: Path) -> PublishProfile:
    source_name = path.name
    try:
        raw_content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"读取发布配置文件失败 ({source_name}): {exc}") from exc

    try:
        data = json.loads(raw_content)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"发布配置文件 JSON 格式错误 ({source_name}): {exc.msg}") from exc

    if not isinstance(data, dict):
        raise ConfigError(f"发布配置文件根节点必须是 JSON 对象 ({source_name})")

    default_id = path.stem
    profile_id = _parse_str_field(data, "id", default_id, source_name=source_name).strip()
    if not profile_id:
        raise ConfigError(f"发布配置 {source_name} 的 id 不能为空")

    name = _parse_str_field(data, "name", profile_id, source_name=source_name).strip() or profile_id

    raw_enabled = data.get("enabled", True)
    if isinstance(raw_enabled, bool):
        enabled = raw_enabled
    else:
        enabled = parse_bool(str(raw_enabled), default=True)

    raw_channel_id = data.get("channel_id")
    if isinstance(raw_channel_id, int):
        channel_id: Optional[ChatTarget] = raw_channel_id
    elif isinstance(raw_channel_id, str):
        channel_id = parse_chat_id(raw_channel_id, name=f"{source_name}:channel_id")
    elif raw_channel_id is None:
        channel_id = None
    else:
        raise ConfigError(f"发布配置 {source_name} 的 channel_id 必须是数字 ID 或 @username")

    if enabled and channel_id is None:
        raise ConfigError(f"发布配置 {source_name} 已启用但缺少 channel_id")
    if channel_id is None:
        # Placeholder only for disabled profiles missing channel_id.
        channel_id = ""

    filename_prefix = (
        _parse_str_field(data, "filename_prefix", "nodes", source_name=source_name).strip()
        or "nodes"
    )
    caption_title = _parse_str_field(
        data, "caption_title", "「自动订阅更新」", source_name=source_name
    ).strip()

    raw_include_stats = data.get("include_stats", True)
    if isinstance(raw_include_stats, bool):
        include_stats = raw_include_stats
    else:
        include_stats = parse_bool(str(raw_include_stats), default=True)

    caption_header = _parse_str_field(data, "caption_header", "", source_name=source_name).strip()
    caption_footer = _parse_str_field(data, "caption_footer", "", source_name=source_name).strip()
    caption_template = _parse_str_field(
        data, "caption_template", "", source_name=source_name
    ).strip()
    buttons = _parse_buttons(data.get("buttons"), source_name=source_name)

    return PublishProfile(
        id=profile_id,
        name=name,
        channel_id=channel_id,
        enabled=enabled,
        filename_prefix=filename_prefix,
        caption_title=caption_title,
        include_stats=include_stats,
        caption_header=caption_header,
        caption_footer=caption_footer,
        caption_template=caption_template,
        buttons=buttons,
        source_file=str(path),
    )


def load_publish_profiles(
    profiles_dir: str,
    fallback_channel_id: Optional[ChatTarget] = None,
) -> Tuple[PublishProfile, ...]:
    """Load enabled publish profiles from *.json files, ignoring *.example.json.

    If no non-example JSON files exist in profiles_dir and fallback_channel_id is provided,
    returns a single backward-compatible default profile.
    """
    dir_path = Path(profiles_dir)
    json_files: List[Path] = []
    if dir_path.exists():
        if not dir_path.is_dir():
            raise ConfigError(f"PUBLISH_PROFILES_DIR 不是目录: {profiles_dir}")
        json_files = sorted(
            p
            for p in dir_path.iterdir()
            if p.is_file()
            and p.suffix.lower() == ".json"
            and not p.name.lower().endswith(".example.json")
        )

    if not json_files:
        if fallback_channel_id is not None and str(fallback_channel_id).strip() != "":
            return (PublishProfile.default_for_channel(fallback_channel_id),)
        return ()

    seen_ids = set()
    enabled_profiles: List[PublishProfile] = []
    for path in json_files:
        profile = _parse_profile_file(path)
        if profile.id in seen_ids:
            raise ConfigError(
                f"发布配置存在重复 id={profile.id!r}（冲突文件: {path.name}）"
            )
        seen_ids.add(profile.id)
        if profile.enabled:
            enabled_profiles.append(profile)

    if not enabled_profiles:
        raise ConfigError(
            f"目录 {profiles_dir} 中存在发布配置文件，但全部处于 enabled=false 状态"
        )
    return tuple(enabled_profiles)


def build_inline_keyboard(
    buttons: Sequence[Sequence[PublishButton]],
) -> Optional[InlineKeyboardMarkup]:
    """Convert profile button rows into an aiogram InlineKeyboardMarkup."""
    if not buttons:
        return None
    keyboard_rows: List[List[InlineKeyboardButton]] = []
    for row in buttons:
        if not row:
            continue
        keyboard_rows.append(
            [InlineKeyboardButton(text=btn.text, url=btn.url) for btn in row]
        )
    if not keyboard_rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
