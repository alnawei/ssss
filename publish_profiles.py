"""Multi-version publish profile loader, validator, multi-channel targets, and Telegram inline keyboard builder."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from config import ConfigError, parse_bool, parse_chat_id

ChatTarget = Union[int, str]

_ALLOWED_BUTTON_SCHEMES = frozenset({"http", "https", "tg"})
_ALLOWED_BUTTON_TYPES = frozenset({"url", "text", "copy"})
_MAX_CALLBACK_BYTES = 64
_MAX_ALERT_CHARS = 200
_MAX_COPY_TEXT_CHARS = 256


@dataclass(frozen=True)
class PublishButton:
    text: str
    url: str = ""
    button_type: str = "url"  # "url" | "text" | "copy"
    alert_text: str = ""
    show_alert: bool = True
    copy_text: str = ""
    callback_data: str = ""


@dataclass(frozen=True)
class PublishProfile:
    id: str
    name: str
    channel_id: ChatTarget = ""
    channel_ids: Tuple[ChatTarget, ...] = ()
    enabled: bool = True
    filename_prefix: str = "nodes"
    caption_title: str = "「自动订阅更新」"
    include_stats: bool = True
    caption_header: str = ""
    caption_footer: str = ""
    caption_template: str = ""
    buttons: Tuple[Tuple[PublishButton, ...], ...] = ()
    source_file: str = ""

    def __post_init__(self) -> None:
        normalized: List[ChatTarget] = []
        seen = set()
        for cid in self.channel_ids:
            key = str(cid)
            if key and key not in seen:
                seen.add(key)
                normalized.append(cid)
        if not normalized and str(self.channel_id).strip() != "":
            normalized.append(self.channel_id)
        object.__setattr__(self, "channel_ids", tuple(normalized))
        if normalized and str(self.channel_id).strip() == "":
            object.__setattr__(self, "channel_id", normalized[0])

    def delivery_targets(self) -> Tuple[Tuple[str, ChatTarget], ...]:
        """Return (delivery_key, chat_id) tuples for SQLite per-channel tracking.

        Single-channel profiles preserve the bare `profile.id` key for backward compatibility.
        Multi-channel profiles use `<profile.id>@<channel_id>` so partial retries stay isolated.
        """
        if not self.channel_ids:
            return ()
        if len(self.channel_ids) == 1:
            return ((self.id, self.channel_ids[0]),)
        return tuple((f"{self.id}@{cid}", cid) for cid in self.channel_ids)

    @classmethod
    def default_for_channel(cls, channel_id: ChatTarget) -> "PublishProfile":
        return cls(
            id="default",
            name="默认发布频道",
            channel_id=channel_id,
            channel_ids=(channel_id,),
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


def _strip_json_comments(text: str) -> str:
    """Strip // and /* */ comments outside JSON string literals so hand-edited JSONC files still load."""
    out: List[str] = []
    i = 0
    n = len(text)
    in_string = False
    escaped = False

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""

        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and nxt == "/":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
            continue

        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _make_callback_data(profile_id: str, row_idx: int, col_idx: int) -> str:
    safe_id = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in profile_id)
    candidate = f"pbtn:{safe_id}:{row_idx}:{col_idx}"
    if len(candidate.encode("utf-8")) <= _MAX_CALLBACK_BYTES:
        return candidate
    short_hash = hashlib.sha256(profile_id.encode("utf-8")).hexdigest()[:12]
    return f"pbtn:{short_hash}:{row_idx}:{col_idx}"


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


def _parse_button_item(
    item: Any,
    *,
    source_name: str,
    profile_id: str,
    row_idx: int,
    col_idx: int,
) -> PublishButton:
    if not isinstance(item, dict):
        raise ConfigError(f"发布配置 {source_name} 的按钮项必须是对象")

    # Ignore human-readable comment keys prefixed with "_"
    cleaned = {k: v for k, v in item.items() if not (isinstance(k, str) and k.startswith("_"))}

    raw_text = cleaned.get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ConfigError(f"发布配置 {source_name} 存在空的按钮 text")
    btn_text = raw_text.strip()

    raw_type = cleaned.get("type")
    if raw_type is None or str(raw_type).strip() == "":
        if cleaned.get("url"):
            button_type = "url"
        elif cleaned.get("copy_text"):
            button_type = "copy"
        else:
            button_type = "text"
    else:
        button_type = str(raw_type).strip().lower()

    if button_type not in _ALLOWED_BUTTON_TYPES:
        raise ConfigError(
            f"发布配置 {source_name} 的按钮 type 无效: {button_type!r}（仅支持 text、copy 或 url）"
        )

    if button_type == "url":
        url = _validate_button_url(cleaned.get("url"), source_name=source_name)
        return PublishButton(text=btn_text, url=url, button_type="url")

    if button_type == "copy":
        raw_copy = cleaned.get("copy_text")
        if not isinstance(raw_copy, str) or not raw_copy.strip():
            raise ConfigError(
                f"发布配置 {source_name} 的 copy 类型按钮 {btn_text!r} 缺少非空 copy_text"
            )
        copy_value = raw_copy.strip()
        if len(copy_value) > _MAX_COPY_TEXT_CHARS:
            raise ConfigError(
                f"发布配置 {source_name} 的按钮 copy_text 超过 Telegram 上限（{len(copy_value)} > {_MAX_COPY_TEXT_CHARS} 字符）"
            )
        return PublishButton(text=btn_text, button_type="copy", copy_text=copy_value)

    # button_type == "text" (callback alert popup)
    raw_alert = cleaned.get("alert_text", "")
    if raw_alert is None:
        alert_text = ""
    elif isinstance(raw_alert, str):
        alert_text = raw_alert.strip()
    else:
        raise ConfigError(f"发布配置 {source_name} 的按钮 alert_text 必须是字符串")
    if len(alert_text) > _MAX_ALERT_CHARS:
        raise ConfigError(
            f"发布配置 {source_name} 的按钮 alert_text 超过 Telegram 弹窗上限（{len(alert_text)} > {_MAX_ALERT_CHARS} 字符）"
        )

    raw_show_alert = cleaned.get("show_alert", True)
    if isinstance(raw_show_alert, bool):
        show_alert = raw_show_alert
    else:
        show_alert = parse_bool(str(raw_show_alert), default=True)

    cb_data = _make_callback_data(profile_id, row_idx, col_idx)
    return PublishButton(
        text=btn_text,
        button_type="text",
        alert_text=alert_text,
        show_alert=show_alert,
        callback_data=cb_data,
    )


def _parse_buttons(
    raw_buttons: Any,
    *,
    source_name: str,
    profile_id: str,
) -> Tuple[Tuple[PublishButton, ...], ...]:
    if raw_buttons is None:
        return ()
    if not isinstance(raw_buttons, list):
        raise ConfigError(f"发布配置 {source_name} 的 buttons 字段必须是数组")
    if not raw_buttons:
        return ()

    rows: List[Tuple[PublishButton, ...]] = []
    # Support both 2D row/column arrays ([[btn1, btn2], [btn3]]) and 1D arrays ([btn1, btn2]).
    if all(isinstance(elem, dict) for elem in raw_buttons):
        for row_idx, elem in enumerate(raw_buttons):
            rows.append(
                (
                    _parse_button_item(
                        elem,
                        source_name=source_name,
                        profile_id=profile_id,
                        row_idx=row_idx,
                        col_idx=0,
                    ),
                )
            )
        return tuple(rows)

    for row_idx, row in enumerate(raw_buttons):
        if not isinstance(row, list):
            raise ConfigError(
                f"发布配置 {source_name} 的 buttons 必须统一为二维数组或一维按钮对象数组"
            )
        if not row:
            continue
        parsed_row = tuple(
            _parse_button_item(
                elem,
                source_name=source_name,
                profile_id=profile_id,
                row_idx=row_idx,
                col_idx=col_idx,
            )
            for col_idx, elem in enumerate(row)
        )
        rows.append(parsed_row)
    return tuple(rows)


def _parse_single_channel_id(raw_value: Any, *, field_label: str) -> ChatTarget:
    if isinstance(raw_value, bool):
        raise ConfigError(f"发布配置 {field_label} 必须是数字 ID 或 @username")
    if isinstance(raw_value, int):
        return raw_value
    if isinstance(raw_value, str):
        parsed = parse_chat_id(raw_value, name=field_label)
        if parsed is None:
            raise ConfigError(f"发布配置 {field_label} 不能为空")
        return parsed
    raise ConfigError(f"发布配置 {field_label} 必须是数字 ID 或 @username")


def _parse_channel_targets(
    data: dict[str, Any],
    *,
    source_name: str,
    enabled: bool,
) -> Tuple[ChatTarget, ...]:
    targets: List[ChatTarget] = []
    seen = set()

    def _add(cid: ChatTarget) -> None:
        key = str(cid)
        if key not in seen:
            seen.add(key)
            targets.append(cid)

    if "channel_ids" in data and data["channel_ids"] is not None:
        raw_list = data["channel_ids"]
        if not isinstance(raw_list, list):
            raise ConfigError(f"发布配置 {source_name} 的 channel_ids 必须是数组")
        for idx, elem in enumerate(raw_list):
            if elem is None or (isinstance(elem, str) and not elem.strip()):
                continue
            _add(
                _parse_single_channel_id(
                    elem, field_label=f"{source_name}:channel_ids[{idx}]"
                )
            )

    raw_single = data.get("channel_id")
    if raw_single is not None and not (isinstance(raw_single, str) and not raw_single.strip()):
        _add(_parse_single_channel_id(raw_single, field_label=f"{source_name}:channel_id"))

    if enabled and not targets:
        raise ConfigError(
            f"发布配置 {source_name} 已启用但缺少目标频道，请在 channel_ids 或 channel_id 中至少填写一个频道"
        )
    return tuple(targets)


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

    stripped_content = _strip_json_comments(raw_content)
    try:
        data = json.loads(stripped_content)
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

    channel_ids = _parse_channel_targets(data, source_name=source_name, enabled=enabled)
    primary_channel_id: ChatTarget = channel_ids[0] if channel_ids else ""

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
    buttons = _parse_buttons(
        data.get("buttons"),
        source_name=source_name,
        profile_id=profile_id,
    )

    return PublishProfile(
        id=profile_id,
        name=name,
        channel_id=primary_channel_id,
        channel_ids=channel_ids,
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
        rendered_row: List[InlineKeyboardButton] = []
        for btn in row:
            if btn.button_type == "copy":
                rendered_row.append(
                    InlineKeyboardButton(
                        text=btn.text,
                        copy_text=CopyTextButton(text=btn.copy_text),
                    )
                )
            elif btn.button_type == "text":
                rendered_row.append(
                    InlineKeyboardButton(
                        text=btn.text,
                        callback_data=btn.callback_data,
                    )
                )
            else:
                rendered_row.append(
                    InlineKeyboardButton(
                        text=btn.text,
                        url=btn.url,
                    )
                )
        keyboard_rows.append(rendered_row)
    if not keyboard_rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


def build_callback_registry(
    profiles: Sequence[PublishProfile],
) -> Dict[str, PublishButton]:
    """Build callback_data -> PublishButton map for all enabled text-popup buttons."""
    registry: Dict[str, PublishButton] = {}
    for profile in profiles:
        for row in profile.buttons:
            for btn in row:
                if btn.button_type == "text" and btn.callback_data:
                    registry[btn.callback_data] = btn
    return registry
