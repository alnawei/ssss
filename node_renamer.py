"""Smart region detection and safe renaming across VMess, VLESS, SS, SSR, and Trojan."""

from __future__ import annotations

import base64
import json
import logging
import re
from typing import List, Optional, Tuple
from urllib.parse import quote, urlencode

from node_parser import ParsedNode, encode_urlsafe_b64_no_pad, parse_single_node

logger = logging.getLogger(__name__)

DEFAULT_REGION_LABEL = "🌍 优质节点"

# (canonical_label, flags, chinese_keywords, english_full_names, safe_iso_codes, strict_iso_codes, digit_or_bracket_only_codes)
# - safe_iso_codes: case-insensitive match with non-letter boundaries (e.g. HK, TW, JP, SG, UK)
# - strict_iso_codes: uppercase matches with non-letter boundary; lowercase requires separator+digits (e.g. us-01, de02)
# - digit_or_bracket_only_codes: require digits/brackets even in uppercase to avoid "Node ID", "MY NODE", "SIGN IN", "TRY IT"
_REGION_SPECS: List[
    Tuple[
        str,
        Tuple[str, ...],
        Tuple[str, ...],
        Tuple[str, ...],
        Tuple[str, ...],
        Tuple[str, ...],
        Tuple[str, ...],
    ]
] = [
    ("香港", ("🇭🇰",), ("香港", "深港", "沪港", "京港", "广港", "港"), ("hong kong", "hongkong"), ("HK", "HKG"), (), ()),
    ("台湾", ("🇹🇼",), ("台湾", "台灣", "台北", "高雄", "台中"), ("taiwan", "taipei"), ("TW", "TPE"), (), ()),
    ("新加坡", ("🇸🇬",), ("新加坡", "狮城", "坡县"), ("singapore",), ("SG", "SGP", "SIN"), (), ()),
    ("日本", ("🇯🇵",), ("日本", "东京", "大阪", "福冈", "名古屋"), ("japan", "tokyo", "osaka"), ("JP", "JPN", "TYO", "OSA"), (), ()),
    ("韩国", ("🇰🇷",), ("韩国", "韓國", "首尔", "釜山"), ("korea", "seoul"), ("KR", "KOR", "SEL"), (), ()),
    ("美国", ("🇺🇸",), ("美国", "美國", "洛杉矶", "圣何塞", "西雅图", "纽约", "芝加哥", "达拉斯", "硅谷"), ("united states", "america", "los angeles", "san jose", "seattle", "new york", "chicago", "dallas", "silicon valley"), ("USA", "LAX", "SJC", "NYC"), ("US",), ()),
    ("英国", ("🇬🇧",), ("英国", "英國", "伦敦", "曼彻斯特"), ("united kingdom", "britain", "england", "london"), ("UK", "GBR", "LON"), ("GB",), ()),
    ("德国", ("🇩🇪",), ("德国", "德國", "法兰克福", "柏林"), ("germany", "frankfurt", "berlin"), ("DEU", "FRA"), ("DE",), ()),
    ("法国", ("🇫🇷",), ("法国", "法國", "巴黎", "马赛"), ("france", "paris"), ("PAR",), ("FR",), ()),
    ("加拿大", ("🇨🇦",), ("加拿大", "多伦多", "温哥华"), ("canada", "toronto", "vancouver"), ("CAN",), ("CA",), ()),
    ("芬兰", ("🇫🇮",), ("芬兰", "芬蘭", "赫尔辛基"), ("finland", "helsinki"), ("FIN",), ("FI",), ()),
    ("荷兰", ("🇳🇱",), ("荷兰", "荷蘭", "阿姆斯特丹"), ("netherlands", "holland", "amsterdam"), ("NL", "NLD", "AMS"), (), ()),
    ("俄罗斯", ("🇷🇺",), ("俄罗斯", "俄羅斯", "莫斯科", "圣彼得堡"), ("russia", "moscow"), ("RU", "RUS", "MOW"), (), ()),
    ("印度尼西亚", ("🇮🇩",), ("印度尼西亚", "印尼", "雅加达"), ("indonesia", "jakarta"), ("IDN",), (), ("ID",)),
    ("印度", ("🇮🇳",), ("印度", "孟买", "新德里", "班加罗尔"), ("india", "mumbai", "bangalore"), ("IND",), (), ("IN",)),
    ("澳大利亚", ("🇦🇺",), ("澳大利亚", "澳洲", "悉尼", "墨尔本"), ("australia", "sydney", "melbourne"), ("AU", "AUS", "SYD"), (), ()),
    ("意大利", ("🇮🇹",), ("意大利", "義大利", "米兰", "罗马"), ("italy", "milan", "rome"), ("ITA",), (), ("IT",)),
    ("马来西亚", ("🇲🇾",), ("马来西亚", "馬來西亞", "大马", "吉隆坡"), ("malaysia", "kuala lumpur"), ("MYS",), (), ("MY",)),
    ("泰国", ("🇹🇭",), ("泰国", "泰國", "曼谷"), ("thailand", "bangkok"), ("TH", "THA", "BKK"), (), ()),
    ("越南", ("🇻🇳",), ("越南", "胡志明", "河内"), ("vietnam", "hanoi", "saigon"), ("VN", "VNM"), (), ()),
    ("巴西", ("🇧🇷",), ("巴西", "圣保罗"), ("brazil", "sao paulo"), ("BR", "BRA"), (), ()),
    ("土耳其", ("🇹🇷",), ("土耳其", "伊斯坦布尔"), ("turkey", "istanbul"), ("TUR",), ("TR",), ()),
    ("瑞士", ("🇨🇭",), ("瑞士", "苏黎世", "日内瓦"), ("switzerland", "zurich"), ("CHE",), ("CH",), ()),
    ("波兰", ("🇵🇱",), ("波兰", "波蘭", "华沙"), ("poland", "warsaw"), ("POL",), ("PL",), ()),
    ("瑞典", ("🇸🇪",), ("瑞典", "斯德哥尔摩"), ("sweden", "stockholm"), ("SWE",), ("SE",), ()),
    ("西班牙", ("🇪🇸",), ("西班牙", "马德里", "巴塞罗那"), ("spain", "madrid", "barcelona"), ("ESP",), ("ES",), ()),
    ("阿根廷", ("🇦🇷",), ("阿根廷", "布宜诺斯艾利斯"), ("argentina",), ("ARG",), ("AR",), ()),
    ("南非", ("🇿🇦",), ("南非", "约翰内斯堡"), ("south africa",), ("ZA", "ZAF"), (), ()),
    ("阿联酋", ("🇦🇪",), ("阿联酋", "迪拜", "阿布扎比"), ("dubai", "uae", "emirates"), ("AE", "ARE", "DXB"), (), ()),
]


def _compile_region_patterns():
    compiled = []
    for label, flags, cn_words, en_names, safe_codes, strict_codes, extra_strict_codes in _REGION_SPECS:
        en_re = (
            re.compile(
                r"(?<![A-Za-z])(?:" + "|".join(re.escape(n) for n in en_names) + r")(?![A-Za-z])",
                re.IGNORECASE,
            )
            if en_names
            else None
        )
        safe_re = (
            re.compile(
                r"(?<![A-Za-z])(?:" + "|".join(re.escape(c) for c in safe_codes) + r")(?![A-Za-z])",
                re.IGNORECASE,
            )
            if safe_codes
            else None
        )
        strict_upper_re = (
            re.compile(
                r"(?<![A-Za-z])(?:" + "|".join(re.escape(c) for c in strict_codes) + r")(?![A-Za-z])",
            )
            if strict_codes
            else None
        )
        strict_lower_re = (
            re.compile(
                r"(?<![A-Za-z])(?:"
                + "|".join(re.escape(c.lower()) for c in strict_codes)
                + r")(?=[-_\s]?\d+(?![A-Za-z]))",
            )
            if strict_codes
            else None
        )
        extra_strict_re = (
            re.compile(
                r"(?:\[(?:"
                + "|".join(re.escape(c) for c in extra_strict_codes)
                + r")\]|\((?:"
                + "|".join(re.escape(c) for c in extra_strict_codes)
                + r")\)|(?<![A-Za-z0-9])(?:"
                + "|".join(re.escape(c) for c in extra_strict_codes)
                + r")(?:[-_]?\d{1,3})(?![A-Za-z]))",
                re.IGNORECASE,
            )
            if extra_strict_codes
            else None
        )
        compiled.append((label, flags, cn_words, en_re, safe_re, strict_upper_re, strict_lower_re, extra_strict_re))
    return compiled


_COMPILED_REGIONS = _compile_region_patterns()


def detect_region(original_name: str) -> str:
    """Detect country/region from node name while avoiding common English word false positives."""
    name = (original_name or "").strip()
    if not name:
        return DEFAULT_REGION_LABEL

    # 1. Flag emojis
    for label, flags, *_ in _COMPILED_REGIONS:
        if any(flag in name for flag in flags):
            return label

    # 2. Chinese keywords (match multi-char keywords first; e.g., 印度尼西亚 before 印度)
    for label, _flags, cn_words, *_ in _COMPILED_REGIONS:
        if any(word in name for word in cn_words):
            return label

    # 3. Full English country/city names
    for label, _flags, _cn, en_re, *_ in _COMPILED_REGIONS:
        if en_re and en_re.search(name):
            return label

    # 4. Safe ISO/airport codes (non-letter boundary, case-insensitive)
    for label, _flags, _cn, _en, safe_re, *_ in _COMPILED_REGIONS:
        if safe_re and safe_re.search(name):
            return label

    # 5. Ambiguous 2-letter codes: uppercase standalone OR lowercase followed by digits
    for label, _flags, _cn, _en, _safe, strict_upper_re, strict_lower_re, extra_strict_re in _COMPILED_REGIONS:
        if strict_upper_re and strict_upper_re.search(name):
            return label
        if strict_lower_re and strict_lower_re.search(name):
            return label
        if extra_strict_re and extra_strict_re.search(name):
            return label

    return DEFAULT_REGION_LABEL


def build_node_name(original_name: str, custom_suffix: str) -> Tuple[str, str]:
    """Return (new_name, region_label) preserving CUSTOM_SUFFIX concatenation rule."""
    region_label = detect_region(original_name)
    suffix = (custom_suffix or "").strip()
    new_name = f"{region_label} {suffix}".strip()
    return new_name, region_label


def _rename_vmess(parsed_node: ParsedNode, new_name: str) -> str:
    data = dict(parsed_node.parsed_data["vmess_json"])
    data["ps"] = new_name
    encoded = base64.b64encode(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return f"vmess://{encoded}"


def _rename_fragment_uri(parsed_node: ParsedNode, new_name: str) -> str:
    base_uri = parsed_node.parsed_data["base_uri"]
    return f"{base_uri}#{quote(new_name, safe='')}"


def _rename_ssr(parsed_node: ParsedNode, new_name: str) -> str:
    main_part = parsed_node.parsed_data["main_part"]
    query_sep = parsed_node.parsed_data.get("query_sep", "/?")
    original_pairs: List[Tuple[str, str]] = list(parsed_node.parsed_data.get("query_pairs", []))

    new_remarks_b64 = encode_urlsafe_b64_no_pad(new_name)
    updated_pairs: List[Tuple[str, str]] = []
    replaced = False
    for key, value in original_pairs:
        if key.lower() == "remarks":
            updated_pairs.append(("remarks", new_remarks_b64))
            replaced = True
        else:
            updated_pairs.append((key, value))
    if not replaced:
        updated_pairs.append(("remarks", new_remarks_b64))

    query_str = urlencode(updated_pairs)
    full_decoded = f"{main_part}{query_sep}{query_str}"
    return f"ssr://{encode_urlsafe_b64_no_pad(full_decoded)}"


def rename_node(parsed_node: ParsedNode, custom_suffix: str) -> Tuple[str, str]:
    """Rename a ParsedNode returning (renamed_uri, region_label). Never drops valid nodes."""
    new_name, region_label = build_node_name(parsed_node.original_name, custom_suffix)
    try:
        if parsed_node.protocol == "vmess":
            return _rename_vmess(parsed_node, new_name), region_label
        if parsed_node.protocol in {"vless", "trojan", "ss"}:
            return _rename_fragment_uri(parsed_node, new_name), region_label
        if parsed_node.protocol == "ssr":
            return _rename_ssr(parsed_node, new_name), region_label
        return parsed_node.raw_uri, region_label
    except Exception as exc:
        logger.warning(
            "节点重命名失败，保留原链接（协议=%s）: %s",
            parsed_node.protocol,
            exc,
        )
        return parsed_node.raw_uri, region_label


def smart_rename_node(node_link: str, custom_suffix: str) -> str:
    """Backward-compatible wrapper matching the legacy node_bot.py helper signature."""
    try:
        parsed = parse_single_node(node_link)
        renamed, _region = rename_node(parsed, custom_suffix)
        return renamed
    except Exception as exc:
        logger.warning("智能改名失败，保留原链接: %s", exc)
        return node_link
