"""Tests for region detection accuracy, false-positive prevention, and 5-protocol renaming (including SSR)."""

from __future__ import annotations

import base64
import json
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest

from node_parser import decode_base64_flexible, parse_single_node
from node_renamer import DEFAULT_REGION_LABEL, detect_region, rename_node, smart_rename_node
from tests.conftest import make_ss_sip002, make_ssr, make_trojan, make_vless, make_vmess


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("🇭🇰 香港 IPLC 01", "香港"),
        ("TW-01 Taipei", "台湾"),
        ("🇸🇬 Singapore 02", "新加坡"),
        ("jp-01", "日本"),
        ("KR-Seoul-03", "韩国"),
        ("US-01 Los Angeles", "美国"),
        ("us02", "美国"),
        ("UK London 01", "英国"),
        ("DE-Frankfurt-01", "德国"),
        ("de-01", "德国"),
        ("FR-Paris-01", "法国"),
        ("fr_02", "法国"),
        ("印度尼西亚 雅加达", "印度尼西亚"),
        ("印尼-01", "印度尼西亚"),
        ("印度 孟买", "印度"),
        ("NL Amsterdam", "荷兰"),
        ("CA-01 Toronto", "加拿大"),
        ("RU Moscow", "俄罗斯"),
        ("FI-Helsinki", "芬兰"),
        ("[ID] Jakarta 1", "印度尼西亚"),
        ("MY-01", "马来西亚"),
    ],
)
def test_detect_region_positive_cases(name: str, expected: str):
    assert detect_region(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        "Premium Node 01",
        "Cloudflare Free Server",
        "Just A Fast House",
        "Update Service Link",
        "Join us for speed",
        "Sign in required",
        "My personal route",
        "Try it today",
        "Node ID 42",
        "User ID 99",
        "Alpha Beta Gamma",
        "",
    ],
)
def test_detect_region_avoids_false_positives(name: str):
    assert detect_region(name) == DEFAULT_REGION_LABEL


def test_rename_all_five_protocols_roundtrip():
    suffix = "| 定制：@demo"

    # VMess
    vm_node = parse_single_node(make_vmess(ps="HK-01"))
    vm_renamed, vm_region = rename_node(vm_node, suffix)
    assert vm_region == "香港"
    vm_json = json.loads(base64.b64decode(vm_renamed[8:]).decode("utf-8"))
    assert vm_json["ps"] == f"香港 {suffix}"
    assert vm_json["add"] == "hk.example.com"

    # VLESS
    vl_node = parse_single_node(make_vless(name="JP-02"))
    vl_renamed, vl_region = rename_node(vl_node, suffix)
    assert vl_region == "日本"
    assert unquote(urlsplit(vl_renamed).fragment) == f"日本 {suffix}"

    # Trojan
    tr_node = parse_single_node(make_trojan(name="新加坡 01"))
    tr_renamed, tr_region = rename_node(tr_node, suffix)
    assert tr_region == "新加坡"
    assert unquote(urlsplit(tr_renamed).fragment) == f"新加坡 {suffix}"

    # SS
    ss_node = parse_single_node(make_ss_sip002(name="Cloudflare Free"))
    ss_renamed, ss_region = rename_node(ss_node, suffix)
    assert ss_region == DEFAULT_REGION_LABEL
    assert unquote(urlsplit(ss_renamed).fragment) == f"{DEFAULT_REGION_LABEL} {suffix}"

    # SSR (verify full re-encode preserves password/obfsparam/protoparam/group and updates remarks)
    ssr_orig = make_ssr(
        host="de.example.com",
        port=8443,
        remarks="德国 法兰克福 01",
        obfsparam="obfs.example.com",
        protoparam="999:xyz",
        group="KeepGroup",
    )
    ssr_node = parse_single_node(ssr_orig)
    ssr_renamed, ssr_region = rename_node(ssr_node, suffix)
    assert ssr_region == "德国"
    assert ssr_renamed.startswith("ssr://")
    reparsed = parse_single_node(ssr_renamed)
    assert reparsed.original_name == f"德国 {suffix}"
    assert reparsed.fingerprint == ssr_node.fingerprint
    decoded_ssr = decode_base64_flexible(ssr_renamed[6:]).decode("utf-8")
    _, query = decoded_ssr.split("/?", 1)
    qmap = dict(parse_qsl(query))
    assert decode_base64_flexible(qmap["group"]).decode("utf-8") == "KeepGroup"
    assert decode_base64_flexible(qmap["obfsparam"]).decode("utf-8") == "obfs.example.com"
    assert decode_base64_flexible(qmap["protoparam"]).decode("utf-8") == "999:xyz"


def test_smart_rename_wrapper_preserves_corrupted_link():
    bad = "vmess://corrupted-payload!!!"
    assert smart_rename_node(bad, "| suffix") == bad
