"""Tests for multi-protocol node parsing, format diagnostics, fault isolation, and fingerprinting."""

from __future__ import annotations

import base64

from node_parser import parse_single_node, parse_subscription
from tests.conftest import (
    make_ss_legacy,
    make_ss_sip002,
    make_ssr,
    make_trojan,
    make_vless,
    make_vmess,
)


def test_parse_all_five_protocols_raw_uri():
    nodes_text = "\n".join(
        [
            make_vmess(ps="🇭🇰 HK 01"),
            make_vless(name="🇯🇵 JP 01"),
            make_ss_sip002(name="🇺🇸 US 01"),
            make_ssr(remarks="德国 法兰克福 01"),
            make_trojan(name="新加坡 01"),
        ]
    )
    res = parse_subscription(nodes_text)
    assert res.format_detected == "raw_uri"
    assert res.unsupported_reason is None
    assert res.invalid_count == 0
    assert [n.protocol for n in res.nodes] == ["vmess", "vless", "ss", "ssr", "trojan"]
    assert res.nodes[3].original_name == "德国 法兰克福 01"
    assert res.nodes[4].original_name == "新加坡 01"


def test_parse_base64_and_urlsafe_base64_with_bom():
    raw = "\n".join([make_vmess(ps="香港节点"), make_trojan(name="台湾节点")])
    b64 = base64.b64encode(raw.encode("utf-8")).decode("ascii")
    # Insert line breaks and BOM to verify flexible decoding.
    b64_wrapped = "\ufeff" + b64[:40] + "\n" + b64[40:].rstrip("=")
    res = parse_subscription(b64_wrapped)
    assert res.format_detected == "base64"
    assert len(res.nodes) == 2
    assert res.nodes[0].original_name == "香港节点"
    assert res.nodes[1].original_name == "台湾节点"


def test_parse_ssr_with_ipv6_and_utf8_remarks():
    ssr_uri = make_ssr(host="[2001:db8::1]", port=9443, remarks="日本 东京 IPv6 测试")
    node = parse_single_node(ssr_uri)
    assert node.protocol == "ssr"
    assert node.original_name == "日本 东京 IPv6 测试"


def test_corrupted_node_is_isolated():
    valid_a = make_vless(name="Valid A")
    bad_vmess = "vmess://NOT_VALID_BASE64!!!"
    bad_trojan = "trojan://no-port@example.com#bad"
    bad_ssr = "ssr://YWJjZA"  # too few colon fields
    valid_b = make_trojan(name="Valid B")

    payload = "\n".join([valid_a, bad_vmess, bad_trojan, bad_ssr, valid_b])
    res = parse_subscription(payload)
    assert res.format_detected == "raw_uri"
    assert len(res.nodes) == 2
    assert res.invalid_count == 3
    assert res.unsupported_reason is None
    assert len(res.invalid_reasons) == 3


def test_unsupported_formats_report_clear_reasons():
    yaml_res = parse_subscription("mixed-port: 7890\nproxies:\n  - name: test\n")
    assert not yaml_res.nodes
    assert "Clash YAML" in (yaml_res.unsupported_reason or "")

    json_res = parse_subscription('{"outbounds": [{"type": "vless"}]}')
    assert not json_res.nodes
    assert "JSON" in (json_res.unsupported_reason or "")

    html_res = parse_subscription("<!DOCTYPE html><html><body>404</body></html>")
    assert not html_res.nodes
    assert "HTML" in (html_res.unsupported_reason or "")

    empty_res = parse_subscription("   \n  ")
    assert not empty_res.nodes
    assert "为空" in (empty_res.unsupported_reason or "")

    b64_yaml = base64.b64encode(b"proxies:\n  - name: clash\n").decode("ascii")
    b64_yaml_res = parse_subscription(b64_yaml)
    assert not b64_yaml_res.nodes
    assert "Clash YAML" in (b64_yaml_res.unsupported_reason or "")


def test_protocol_aware_fingerprints_ignore_remarks_but_respect_config():
    # VMess: remark changes => same fingerprint; port/path change => different fingerprint
    vm1 = parse_single_node(make_vmess(ps="Old Name"))
    vm2 = parse_single_node(make_vmess(ps="Completely Different Name"))
    vm3 = parse_single_node(make_vmess(ps="Old Name", port=8443))
    vm4 = parse_single_node(make_vmess(ps="Old Name", path="/other"))
    assert vm1.fingerprint == vm2.fingerprint
    assert vm1.fingerprint != vm3.fingerprint
    assert vm1.fingerprint != vm4.fingerprint

    # VLESS: query parameter order shouldn't alter fingerprint, remark ignored
    vl1 = parse_single_node(make_vless(query="type=ws&security=tls", name="A"))
    vl2 = parse_single_node(make_vless(query="security=tls&type=ws", name="B"))
    vl3 = parse_single_node(make_vless(query="security=none&type=ws", name="A"))
    assert vl1.fingerprint == vl2.fingerprint
    assert vl1.fingerprint != vl3.fingerprint

    # SS: SIP002 and Legacy representing the exact same node share fingerprint
    ss_sip = parse_single_node(make_ss_sip002(name="Name 1"))
    ss_leg = parse_single_node(make_ss_legacy(name="Name 2"))
    ss_diff = parse_single_node(make_ss_sip002(password="different-password"))
    assert ss_sip.fingerprint == ss_leg.fingerprint
    assert ss_sip.fingerprint != ss_diff.fingerprint

    # SSR: remarks and group ignored, obfsparam/password respected
    ssr1 = parse_single_node(make_ssr(remarks="Name A", group="Group1"))
    ssr2 = parse_single_node(make_ssr(remarks="Name B", group="Group2"))
    ssr3 = parse_single_node(make_ssr(remarks="Name A", obfsparam="other.cdn.com"))
    assert ssr1.fingerprint == ssr2.fingerprint
    assert ssr1.fingerprint != ssr3.fingerprint
