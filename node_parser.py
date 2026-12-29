"""Subscription decoding, multi-protocol node parsing, and protocol-aware fingerprinting."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlsplit

SUPPORTED_PROTOCOLS = ("vmess", "vless", "ss", "ssr", "trojan")
_NODE_SCHEME_RE = re.compile(r"^(vmess|vless|ss|ssr|trojan)://", re.IGNORECASE)
_HTML_HINT_RE = re.compile(r"<!doctype\s+html|<html[\s>]", re.IGNORECASE)
_CLASH_HINT_RE = re.compile(
    r"(?m)^\s*(?:proxies|proxy-groups|mixed-port|port|rules)\s*:",
)
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ParsedNode:
    protocol: str
    raw_uri: str
    original_name: str
    fingerprint: str
    parsed_data: Dict[str, Any]


@dataclass
class ParseSubscriptionResult:
    nodes: List[ParsedNode] = field(default_factory=list)
    invalid_count: int = 0
    invalid_reasons: List[str] = field(default_factory=list)
    format_detected: str = "unknown"
    unsupported_reason: Optional[str] = None


def decode_base64_flexible(data: str) -> bytes:
    """Decode standard or URL-safe Base64 ignoring whitespace and missing padding."""
    cleaned = _WHITESPACE_RE.sub("", data or "")
    if not cleaned:
        raise ValueError("empty base64 input")
    # Normalize URL-safe alphabet while keeping standard alphabet valid.
    normalized = cleaned.replace("-", "+").replace("_", "/")
    padding = "=" * ((4 - len(normalized) % 4) % 4)
    return base64.b64decode(normalized + padding, validate=False)


def encode_urlsafe_b64_no_pad(text: str) -> str:
    """Encode UTF-8 text into unpadded URL-safe Base64 (used by SSR)."""
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _compute_fingerprint(payload: Dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sorted_query_items(query: str) -> List[Tuple[str, str]]:
    items = [(k.lower(), v) for k, v in parse_qsl(query, keep_blank_values=True)]
    items.sort()
    return items


def _detect_non_uri_format_reason(text: str) -> Optional[str]:
    stripped = text.strip()
    if not stripped:
        return "订阅内容为空"
    if _HTML_HINT_RE.search(stripped[:2048]):
        return "返回内容为 HTML 页面，而非有效节点订阅"
    if _CLASH_HINT_RE.search(stripped[:4096]):
        return "检测到 Clash YAML 格式，当前版本仅支持 Base64 / 原始 URI 订阅"
    if (stripped.startswith("{") and stripped.endswith("}")) or (
        stripped.startswith("[") and stripped.endswith("]")
    ):
        try:
            json.loads(stripped)
            return "检测到 JSON 配置格式（如 Sing-box/Clash），当前版本仅支持 Base64 / 原始 URI 订阅"
        except json.JSONDecodeError:
            pass
    return None


def _parse_vmess(raw_uri: str) -> ParsedNode:
    payload_str = raw_uri[8:].strip()
    if "#" in payload_str:
        payload_str = payload_str.split("#", 1)[0]
    decoded = decode_base64_flexible(payload_str).decode("utf-8")
    data = json.loads(decoded)
    if not isinstance(data, dict):
        raise ValueError("vmess payload is not a JSON object")

    host = str(data.get("add", "")).strip()
    port_raw = data.get("port", "")
    user_id = str(data.get("id", "")).strip()
    if not host or not user_id:
        raise ValueError("vmess missing host or id")
    try:
        port = int(str(port_raw).strip())
    except ValueError as exc:
        raise ValueError("vmess invalid port") from exc
    if not (1 <= port <= 65535):
        raise ValueError("vmess port out of range")

    original_name = str(data.get("ps", "") or "")
    fingerprint = _compute_fingerprint(
        {
            "protocol": "vmess",
            "add": host.lower(),
            "port": port,
            "id": user_id,
            "aid": str(data.get("aid", "0")),
            "scy": str(data.get("scy", "") or data.get("security", "")).lower(),
            "net": str(data.get("net", "")).lower(),
            "type": str(data.get("type", "")).lower(),
            "host": str(data.get("host", "")).strip().lower(),
            "path": str(data.get("path", "")).strip(),
            "tls": str(data.get("tls", "")).strip().lower(),
            "sni": str(data.get("sni", "")).strip().lower(),
            "alpn": str(data.get("alpn", "")).strip(),
            "fp": str(data.get("fp", "")).strip(),
        }
    )
    return ParsedNode(
        protocol="vmess",
        raw_uri=raw_uri,
        original_name=original_name,
        fingerprint=fingerprint,
        parsed_data={"vmess_json": data},
    )


def _parse_url_style(raw_uri: str, protocol: str) -> ParsedNode:
    parsed = urlsplit(raw_uri)
    host = parsed.hostname
    if not host:
        raise ValueError(f"{protocol} missing hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{protocol} invalid port") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError(f"{protocol} missing or out-of-range port")

    auth = unquote(parsed.username or "")
    if not auth:
        raise ValueError(f"{protocol} missing authentication token")

    base_uri = raw_uri.split("#", 1)[0]
    original_name = unquote(parsed.fragment) if parsed.fragment else ""
    query_items = _sorted_query_items(parsed.query)

    fingerprint = _compute_fingerprint(
        {
            "protocol": protocol,
            "auth": auth,
            "host": host.lower(),
            "port": port,
            "query": query_items,
        }
    )
    return ParsedNode(
        protocol=protocol,
        raw_uri=raw_uri,
        original_name=original_name,
        fingerprint=fingerprint,
        parsed_data={"base_uri": base_uri},
    )


def _split_host_port(host_port: str) -> Tuple[str, int]:
    value = host_port.strip()
    if value.startswith("["):
        end_bracket = value.find("]")
        if end_bracket == -1:
            raise ValueError("ss malformed IPv6 host")
        host = value[1:end_bracket]
        rest = value[end_bracket + 1 :]
        if not rest.startswith(":"):
            raise ValueError("ss missing IPv6 port")
        port_str = rest[1:]
    else:
        if ":" not in value:
            raise ValueError("ss missing port")
        host, port_str = value.rsplit(":", 1)
    host = host.strip()
    if not host:
        raise ValueError("ss empty host")
    try:
        port = int(port_str.strip())
    except ValueError as exc:
        raise ValueError("ss invalid port") from exc
    if not (1 <= port <= 65535):
        raise ValueError("ss port out of range")
    return host, port


def _parse_ss_credentials(userinfo: str) -> Tuple[str, str]:
    decoded_candidate = unquote(userinfo)
    if ":" in decoded_candidate:
        method, password = decoded_candidate.split(":", 1)
    else:
        creds = decode_base64_flexible(decoded_candidate).decode("utf-8")
        if ":" not in creds:
            raise ValueError("ss credentials missing colon separator")
        method, password = creds.split(":", 1)
    method = method.strip()
    if not method:
        raise ValueError("ss empty cipher method")
    return method, password


def _parse_ss(raw_uri: str) -> ParsedNode:
    base_uri, fragment = (raw_uri.split("#", 1) + [""])[:2]
    original_name = unquote(fragment) if fragment else ""
    body = base_uri[5:].strip()
    if not body:
        raise ValueError("ss empty body")

    query = ""
    if "@" in body:
        # SIP002: ss://userinfo@host:port/?plugin=...#name
        userinfo, host_and_query = body.split("@", 1)
        if "?" in host_and_query:
            host_part, query = host_and_query.split("?", 1)
            host_part = host_part.rstrip("/")
        else:
            host_part = host_and_query.rstrip("/")
        method, password = _parse_ss_credentials(userinfo)
        host, port = _split_host_port(host_part)
    else:
        # Legacy full Base64: ss://base64(method:password@host:port)#name
        decoded = decode_base64_flexible(body).decode("utf-8")
        if "#" in decoded and not original_name:
            decoded, inner_frag = decoded.split("#", 1)
            original_name = inner_frag
        if "@" not in decoded:
            raise ValueError("ss legacy format missing '@'")
        creds, host_and_query = decoded.rsplit("@", 1)
        if "?" in host_and_query:
            host_part, query = host_and_query.split("?", 1)
            host_part = host_part.rstrip("/")
        else:
            host_part = host_and_query.rstrip("/")
        if ":" not in creds:
            raise ValueError("ss legacy credentials missing ':'")
        method, password = creds.split(":", 1)
        method = method.strip()
        if not method:
            raise ValueError("ss empty cipher method")
        host, port = _split_host_port(host_part)

    fingerprint = _compute_fingerprint(
        {
            "protocol": "ss",
            "method": method.lower(),
            "password": password,
            "host": host.lower(),
            "port": port,
            "query": _sorted_query_items(query),
        }
    )
    return ParsedNode(
        protocol="ss",
        raw_uri=raw_uri,
        original_name=original_name,
        fingerprint=fingerprint,
        parsed_data={"base_uri": base_uri},
    )


def _decode_ssr_param(b64_val: str) -> str:
    if not b64_val:
        return ""
    try:
        return decode_base64_flexible(b64_val).decode("utf-8")
    except Exception:
        return b64_val


def _parse_ssr(raw_uri: str) -> ParsedNode:
    body = raw_uri[6:].strip()
    if "#" in body:
        body = body.split("#", 1)[0]
    decoded = decode_base64_flexible(body).decode("utf-8")

    query_sep = "/?"
    if "/?" in decoded:
        main_part, query_part = decoded.split("/?", 1)
    elif "?" in decoded:
        main_part, query_part = decoded.split("?", 1)
        query_sep = "?"
    else:
        main_part, query_part = decoded, ""

    parts = main_part.rsplit(":", 5)
    if len(parts) != 6:
        raise ValueError("ssr main segment must contain 6 colon-separated fields")

    host, port_str, ssr_protocol, method, obfs, password_b64 = parts
    host = host.strip()
    if not host:
        raise ValueError("ssr empty host")
    try:
        port = int(port_str.strip())
    except ValueError as exc:
        raise ValueError("ssr invalid port") from exc
    if not (1 <= port <= 65535):
        raise ValueError("ssr port out of range")

    password = _decode_ssr_param(password_b64)
    query_pairs: List[Tuple[str, str]] = (
        parse_qsl(query_part, keep_blank_values=True) if query_part else []
    )
    query_map: Dict[str, str] = {k.lower(): v for k, v in query_pairs}

    original_name = _decode_ssr_param(query_map.get("remarks", ""))
    obfsparam = _decode_ssr_param(query_map.get("obfsparam", ""))
    protoparam = _decode_ssr_param(query_map.get("protoparam", ""))

    fingerprint = _compute_fingerprint(
        {
            "protocol": "ssr",
            "host": host.strip("[]").lower(),
            "port": port,
            "ssr_protocol": ssr_protocol.strip().lower(),
            "method": method.strip().lower(),
            "obfs": obfs.strip().lower(),
            "password": password,
            "obfsparam": obfsparam,
            "protoparam": protoparam,
        }
    )
    return ParsedNode(
        protocol="ssr",
        raw_uri=raw_uri,
        original_name=original_name,
        fingerprint=fingerprint,
        parsed_data={
            "main_part": main_part,
            "query_sep": query_sep,
            "query_pairs": query_pairs,
        },
    )


def parse_single_node(line: str) -> ParsedNode:
    """Parse a single proxy URI into a normalized ParsedNode."""
    cleaned = line.strip()
    match = _NODE_SCHEME_RE.match(cleaned)
    if not match:
        raise ValueError("unsupported protocol scheme")
    protocol = match.group(1).lower()
    if protocol == "vmess":
        return _parse_vmess(cleaned)
    if protocol in {"vless", "trojan"}:
        return _parse_url_style(cleaned, protocol)
    if protocol == "ss":
        return _parse_ss(cleaned)
    if protocol == "ssr":
        return _parse_ssr(cleaned)
    raise ValueError(f"unsupported protocol: {protocol}")


def _extract_uri_lines(text: str) -> List[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and _NODE_SCHEME_RE.match(line.strip())
    ]


def parse_subscription(raw_text: str) -> ParseSubscriptionResult:
    """Decode and parse a raw URI or Base64 subscription payload."""
    result = ParseSubscriptionResult()
    cleaned = (raw_text or "").lstrip("\ufeff").strip()
    if not cleaned:
        result.unsupported_reason = "订阅内容为空"
        return result

    candidate_text = cleaned
    uri_lines = _extract_uri_lines(cleaned)
    if uri_lines:
        result.format_detected = "raw_uri"
    else:
        direct_reason = _detect_non_uri_format_reason(cleaned)
        if direct_reason:
            result.unsupported_reason = direct_reason
            return result
        try:
            decoded_bytes = decode_base64_flexible(cleaned)
            decoded_text = decoded_bytes.decode("utf-8")
        except Exception:
            result.unsupported_reason = "订阅既不是原始节点 URI，也无法按 UTF-8 Base64 解码"
            return result

        uri_lines = _extract_uri_lines(decoded_text)
        if not uri_lines:
            decoded_reason = _detect_non_uri_format_reason(decoded_text)
            result.unsupported_reason = (
                decoded_reason or "Base64 解码后未发现受支持的节点协议（VMess/VLESS/SS/SSR/Trojan）"
            )
            return result
        result.format_detected = "base64"
        candidate_text = decoded_text

    for line_no, raw_line in enumerate(candidate_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or not _NODE_SCHEME_RE.match(line):
            continue
        try:
            result.nodes.append(parse_single_node(line))
        except Exception as exc:
            result.invalid_count += 1
            reason = f"第 {line_no} 行节点解析失败: {exc}"
            if len(result.invalid_reasons) < 10:
                result.invalid_reasons.append(reason)

    if not result.nodes and result.invalid_count > 0:
        result.unsupported_reason = f"检测到 {result.invalid_count} 条节点行，但全部损坏或格式无效"

    return result
