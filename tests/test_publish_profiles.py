"""Tests for publish_profiles loader, validator, inline keyboard builder, and custom captions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from config import AppConfig, ConfigError
from publish_profiles import (
    PublishButton,
    PublishProfile,
    build_inline_keyboard,
    load_publish_profiles,
)
from publisher import TELEGRAM_CAPTION_LIMIT, build_channel_caption, build_filename
from subscription_service import SubscriptionProcessResult
from tests.conftest import utc_ts


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _sample_result() -> SubscriptionProcessResult:
    return SubscriptionProcessResult(
        total_urls=2,
        success_urls=2,
        failed_urls=0,
        raw_node_count=6,
        duplicate_node_count=1,
        final_node_count=5,
        protocol_counts={"vmess": 1, "vless": 2, "ss": 1, "ssr": 0, "trojan": 1},
        renamed_nodes=[f"vless://u{i}@example.com:443#n{i}" for i in range(5)],
    )


def test_load_three_profiles_ignores_example_and_disabled(tmp_path: Path):
    _write_json(
        tmp_path / "channel_1.example.json",
        {"id": "ex", "channel_id": -1001, "buttons": []},
    )
    _write_json(
        tmp_path / "channel_1.json",
        {
            "id": "channel_1",
            "name": "版本1",
            "channel_id": -1001001,
            "filename_prefix": "nodes_v1",
            "caption_title": "标题1",
            "caption_header": "头部1",
            "caption_footer": "底部1",
            "buttons": [
                [
                    {"text": "按钮1A", "url": "https://t.me/ch1"},
                    {"text": "按钮1B", "url": "https://example.com/1"},
                ],
                [{"text": "按钮1C", "url": "tg://resolve?domain=admin1"}],
            ],
        },
    )
    _write_json(
        tmp_path / "channel_2.json",
        {
            "id": "channel_2",
            "name": "版本2",
            "channel_id": "@channel_two",
            "filename_prefix": "nodes_v2",
            # 1D array form => 1 button per row
            "buttons": [
                {"text": "按钮2A", "url": "https://t.me/ch2"},
                {"text": "按钮2B", "url": "https://example.com/2"},
            ],
        },
    )
    _write_json(
        tmp_path / "channel_3.json",
        {
            "id": "channel_3",
            "name": "版本3",
            "enabled": False,
            "channel_id": -1001003,
        },
    )

    profiles = load_publish_profiles(str(tmp_path))
    assert [p.id for p in profiles] == ["channel_1", "channel_2"]
    assert profiles[0].channel_id == -1001001
    assert profiles[1].channel_id == "@channel_two"

    kb1 = build_inline_keyboard(profiles[0].buttons)
    assert kb1 is not None
    assert [len(row) for row in kb1.inline_keyboard] == [2, 1]
    assert kb1.inline_keyboard[0][0].text == "按钮1A"
    assert kb1.inline_keyboard[1][0].url == "tg://resolve?domain=admin1"

    kb2 = build_inline_keyboard(profiles[1].buttons)
    assert kb2 is not None
    assert [len(row) for row in kb2.inline_keyboard] == [1, 1]
    assert build_inline_keyboard(()) is None


def test_fallback_to_env_channel_when_no_json_profiles(tmp_path: Path):
    _write_json(tmp_path / "channel_1.example.json", {"id": "example", "channel_id": -1001})
    profiles = load_publish_profiles(str(tmp_path), fallback_channel_id=-100999)
    assert len(profiles) == 1
    assert profiles[0].id == "default"
    assert profiles[0].channel_id == -100999

    assert load_publish_profiles(str(tmp_path / "missing")) == ()


def test_validation_rejects_invalid_profiles(tmp_path: Path):
    # Broken JSON
    bad_json = tmp_path / "broken.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))
    bad_json.unlink()

    # Duplicate ID
    _write_json(tmp_path / "a.json", {"id": "dup", "channel_id": -1001})
    _write_json(tmp_path / "b.json", {"id": "dup", "channel_id": -1002})
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))
    (tmp_path / "b.json").unlink()

    # Invalid button URL scheme
    _write_json(
        tmp_path / "a.json",
        {
            "id": "a",
            "channel_id": -1001,
            "buttons": [[{"text": "bad", "url": "javascript:alert(1)"}]],
        },
    )
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))

    # Empty button text
    _write_json(
        tmp_path / "a.json",
        {
            "id": "a",
            "channel_id": -1001,
            "buttons": [[{"text": "  ", "url": "https://example.com"}]],
        },
    )
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))

    # All disabled
    _write_json(tmp_path / "a.json", {"id": "a", "enabled": False, "channel_id": -1001})
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))


def test_config_allows_missing_output_channel_id_when_profiles_exist(tmp_path: Path):
    _write_json(
        tmp_path / "channel_1.json",
        {"id": "channel_1", "channel_id": -1001001},
    )
    cfg = AppConfig(
        bot_token="123456:TEST_TOKEN",
        monitor_mode="web",
        source_channels=("@public_ch",),
        output_channel_id=None,
        publish_profiles_dir=str(tmp_path),
        cf_worker_url="https://worker.example.workers.dev",
        cf_worker_secret="secret",
        enable_channel_monitor=True,
    )
    cfg.validate_for_runtime()
    loaded = cfg.load_publish_profiles()
    assert len(loaded) == 1
    assert loaded[0].channel_id == -1001001


def test_custom_filename_caption_sections_template_and_html_escape():
    assert build_filename("Source CH", -1001, 42, filename_prefix="nodes_v2") == "nodes_v2.txt"
    assert build_filename(filename="my_sub.txt") == "my_sub.txt"
    assert build_filename(filename="../my sub") == "my_sub.txt"

    result = _sample_result()
    profile_sections = PublishProfile(
        id="channel_1",
        name="版本1",
        channel_id=-1001,
        caption_title="版本1 <标题&A>",
        preview_nodes=3,
        include_stats=False,
        caption_header="头部说明 <ok>",
        caption_footer="底部说明 & 提示",
    )
    caption = build_channel_caption(
        channel_title="来源<频道>",
        message_link="https://t.me/src/1",
        result=result,
        processed_at=utc_ts(),
        profile=profile_sections,
    )
    assert "<b>版本1 &lt;标题&amp;A&gt;</b>" in caption
    assert "头部说明 &lt;ok&gt;" in caption
    assert "底部说明 &amp; 提示" in caption
    assert "<code>" in caption
    assert "条节点" not in caption
    assert "来源频道" not in caption
    assert "VMess 数量" not in caption

    # Template mode escapes both static text and placeholder values and respects 1024-char limit
    profile_tpl = PublishProfile(
        id="channel_2",
        name="版本2",
        channel_id=-1002,
        caption_template="[{profile_id}] {profile_name} <b>raw</b> 来源:{channel_title} 节点:{final_node_count} VLESS:{vless} 备注:{unknown_key}",
    )
    tpl_caption = build_channel_caption(
        channel_title="CH<X&Y>" * 250,
        message_link="https://t.me/src/1",
        result=result,
        processed_at=utc_ts(),
        profile=profile_tpl,
    )
    assert len(tpl_caption) <= TELEGRAM_CAPTION_LIMIT
    assert "[channel_2] 版本2" in tpl_caption
    assert "&lt;b&gt;raw&lt;/b&gt;" in tpl_caption
    assert "节点:5" in tpl_caption
    assert "VLESS:2" in tpl_caption
    assert "{unknown_key}" in tpl_caption


def test_checked_in_example_templates_are_valid():
    examples_dir = Path("publish_profiles")
    for idx in (1, 2, 3):
        path = examples_dir / f"channel_{idx}.example.env"
        assert path.exists()
    from publish_profiles import _parse_env_profile_file, build_callback_registry

    ids = set()
    loaded = []
    for idx in (1, 2, 3):
        prof = _parse_env_profile_file(examples_dir / f"channel_{idx}.example.env")
        assert prof.id == f"channel_{idx}"
        assert prof.id not in ids
        ids.add(prof.id)
        assert prof.filename == "my_sub.txt"
        assert prof.preview_nodes == 5
        assert prof.caption_header == ""
        assert prof.caption_footer == ""
        assert len(prof.channel_ids) == 2
        assert len(prof.delivery_targets()) == 2
        flat_buttons = [btn for row in prof.buttons for btn in row]
        assert len(flat_buttons) == 6
        assert [b.button_type for b in flat_buttons] == [
            "text",
            "text",
            "text",
            "text",
            "url",
            "url",
        ]
        kb = build_inline_keyboard(prof.buttons)
        assert kb is not None
        assert [len(row) for row in kb.inline_keyboard] == [2, 2, 2]
        loaded.append(prof)

    registry = build_callback_registry(loaded)
    assert len(registry) == 12  # 3 templates * 4 text buttons each


def test_flat_env_profile_features_and_validation(tmp_path: Path):
    env_file = tmp_path / "channel_env.env"
    env_file.write_text(
        "\n".join(
            [
                "# 扁平测试配置",
                "ID=flat_1",
                "NAME=扁平版本1",
                "ENABLED=true",
                "CHANNEL_IDS=-10011,-10012,-10011",
                "FILENAME=custom_sub.txt",
                "FILENAME_PREFIX=flat_v1",
                "CAPTION_TITLE=扁平标题",
                "PREVIEW_NODES=3",
                "INCLUDE_STATS=true",
                r"CAPTION_HEADER=第一行\n第二行",
                r"CAPTION_FOOTER=底部提示\n完毕",
                "BUTTONS_PER_ROW=3",
                "TEXT_BTN_SHOW_ALERT=true",
                "TEXT_BTN_1_TEXT=文本1",
                r"TEXT_BTN_1_ALERT=弹窗1\n换行",
                "TEXT_BTN_2_TEXT=文本2",
                "TEXT_BTN_2_ALERT=轻提示2",
                "TEXT_BTN_2_SHOW_ALERT=false",
                "TEXT_BTN_3_TEXT=",
                "TEXT_BTN_3_ALERT=空槽位应跳过",
                "COPY_BTN_1_TEXT=复制口令",
                "COPY_BTN_1_COPY=CODE-999",
                "URL_BTN_1_TEXT=链接1",
                "URL_BTN_1_URL=https://t.me/demo_1",
                "URL_BTN_2_TEXT=",
                "URL_BTN_2_URL=",
            ]
        ),
        encoding="utf-8",
    )
    # Also ensure *.example.env is ignored
    (tmp_path / "channel_ignored.example.env").write_text("ID=ex\nCHANNEL_IDS=-10099\n", encoding="utf-8")

    profiles = load_publish_profiles(str(tmp_path))
    assert len(profiles) == 1
    p = profiles[0]
    assert p.id == "flat_1"
    assert p.channel_ids == (-10011, -10012)
    assert p.filename == "custom_sub.txt"
    assert p.preview_nodes == 3
    assert p.caption_header == "第一行\n第二行"
    assert p.caption_footer == "底部提示\n完毕"
    assert [len(row) for row in p.buttons] == [3, 1]
    assert p.buttons[0][0].button_type == "text"
    assert p.buttons[0][0].alert_text == "弹窗1\n换行"
    assert p.buttons[0][0].show_alert is True
    assert p.buttons[0][1].show_alert is False
    assert p.buttons[0][2].button_type == "copy"
    assert p.buttons[0][2].copy_text == "CODE-999"
    assert p.buttons[1][0].button_type == "url"
    assert p.buttons[1][0].url == "https://t.me/demo_1"

    # Mixed .env + .json duplicate ID must be rejected
    _write_json(tmp_path / "dup.json", {"id": "flat_1", "channel_ids": [-10099]})
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))
    (tmp_path / "dup.json").unlink()

    # PREVIEW_NODES out of range rejected
    env_file.write_text(
        "ID=bad_preview\nCHANNEL_IDS=-1001\nPREVIEW_NODES=11\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))

    # alert_text > 200 chars rejected
    env_file.write_text(
        f"ID=bad_alert\nCHANNEL_IDS=-1001\nTEXT_BTN_1_TEXT=t\nTEXT_BTN_1_ALERT={'x' * 201}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))

    # URL button missing URL rejected
    env_file.write_text(
        "ID=bad_url\nCHANNEL_IDS=-1001\nURL_BTN_1_TEXT=缺链接\nURL_BTN_1_URL=\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))


def test_text_copy_url_buttons_jsonc_and_delivery_targets(tmp_path: Path):
    # JSONC comments must be stripped safely without touching https:// inside strings
    jsonc_file = tmp_path / "channel_jsonc.json"
    jsonc_file.write_text(
        """
        {
          // 顶部行注释
          "id": "ch_multi",
          "channel_ids": [-10010, -10020, -10010, "@extra_ch",],
          /* 块注释 */
          "buttons": [
            [
              {"type": "text", "text": "说明", "alert_text": "弹窗内容,]", "show_alert": true,},
              {"type": "copy", "text": "复制", "copy_text": "COPY-ME-123"},
            ],
            [
              {"type": "url", "text": "官网", "url": "https://example.com/a//b"},
            ],
          ],
        }
        """,
        encoding="utf-8",
    )
    profiles = load_publish_profiles(str(tmp_path))
    assert len(profiles) == 1
    p = profiles[0]
    assert p.channel_ids == (-10010, -10020, "@extra_ch")
    assert p.delivery_targets() == (
        ("ch_multi@-10010", -10010),
        ("ch_multi@-10020", -10020),
        ("ch_multi@@extra_ch", "@extra_ch"),
    )
    kb = build_inline_keyboard(p.buttons)
    assert kb is not None
    assert p.buttons[0][0].alert_text == "弹窗内容,]"
    assert kb.inline_keyboard[0][0].callback_data.startswith("pbtn:ch_multi:")
    assert kb.inline_keyboard[0][1].copy_text.text == "COPY-ME-123"
    assert kb.inline_keyboard[1][0].url == "https://example.com/a//b"

    # Reject alert_text > 200 chars
    _write_json(
        tmp_path / "channel_jsonc.json",
        {
            "id": "bad_alert",
            "channel_ids": [-1001],
            "buttons": [[{"type": "text", "text": "t", "alert_text": "x" * 201}]],
        },
    )
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))

    # Reject copy_text > 256 chars
    _write_json(
        tmp_path / "channel_jsonc.json",
        {
            "id": "bad_copy",
            "channel_ids": [-1001],
            "buttons": [[{"type": "copy", "text": "c", "copy_text": "y" * 257}]],
        },
    )
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))

    # Reject missing channel_ids / channel_id on enabled profile
    _write_json(tmp_path / "channel_jsonc.json", {"id": "no_ch", "channel_ids": []})
    with pytest.raises(ConfigError):
        load_publish_profiles(str(tmp_path))
