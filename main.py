"""
Netease Music Enhanced Plugin for AstrBot
- Author: NachoCrazy
- Repo: https://github.com/NachoCrazy/netease-music-astrbot-plugin
- Features: Interactive song selection, cover display, audio playback, and auto quality fallback.
"""

from __future__ import annotations

import math
import os
import re
import time
import base64
import aiohttp
import asyncio
import shutil
import subprocess
import unicodedata
import urllib.parse
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, NamedTuple

from astrbot.api import star, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.filter.command import GreedyStr
from astrbot.api.message_components import Plain, Image, Record

_llm_tool = getattr(filter, "llm_tool", lambda *args, **kwargs: (lambda fn: fn))

DEFAULT_REQUEST_TIMEOUT = aiohttp.ClientTimeout(
    total=20, connect=10, sock_connect=10, sock_read=20
)


def _as_dict(value: Any) -> dict[str, Any]:
    """Return value if it is a dict, otherwise an empty dict."""
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    """Return value if it is a list, otherwise an empty list."""
    return value if isinstance(value, list) else []


def _first_dict(items: Any) -> dict[str, Any]:
    """Safely return the first dict item from a list-like value."""
    seq = _as_list(items)
    return _as_dict(seq[0]) if seq else {}


def _as_int(value: Any, default: int = 0) -> int:
    """Safely convert numeric JSON values to int; reject bool, None, NaN, and Inf."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(parsed):
        return default
    return int(parsed)


def _format_duration(duration_ms: Any) -> str:
    """Format millisecond duration as m:ss."""
    ms = max(0, _as_int(duration_ms, 0))
    return f"{ms // 60000}:{(ms % 60000) // 1000:02d}"


def _format_artists(raw_artists: Any) -> str:
    """Safely extract artist names from null-prone API payloads."""
    names = []
    for artist in _as_list(raw_artists):
        if isinstance(artist, dict):
            name = str(artist.get("name") or "").strip()
            if name:
                names.append(name)
    return " / ".join(names) if names else "未知歌手"


def _cookie_headers(cookie: Any) -> dict[str, str] | None:
    """Build a sanitized RFC 6265 Cookie header; never place cookies in GET query strings."""
    raw = str(cookie or "")
    pairs: list[str] = []
    for part in re.split(r"[;\r\n]+", raw):
        cleaned = "".join(
            ch for ch in part if ord(ch) >= 0x20 and ord(ch) != 0x7F
        ).strip()
        eq = cleaned.find("=")
        if eq >= 1:
            name = cleaned[:eq].strip()
            value = cleaned[eq + 1 :].strip()
            if name and not any(ch.isspace() for ch in name):
                pairs.append(f"{name}={value}")
    return {"Cookie": "; ".join(pairs)} if pairs else None


def _is_onebot_event(event: AstrMessageEvent) -> bool:
    """Only aiocqhttp (OneBot v11) accepts an audio URL instead of a local file.

    get_platform_name 是 AstrBot 事件的标准接口；轻量替身/其它适配器取不到时
    按「非 OneBot」处理，退回通用的 Record 发送路径。
    """
    getter = getattr(event, "get_platform_name", None)
    return bool(callable(getter) and getter() == "aiocqhttp")


def _err_brief(exc: BaseException) -> str:
    """Summarize an exception without echoing sensitive URLs or headers."""
    status = getattr(exc, "status", None)
    return f"{type(exc).__name__}({status})" if status else type(exc).__name__


# --- 音源结果 ---
class AudioResult(NamedTuple):
    """音源探测结果。只有 status == "ok" 时 url 才非空，试听片段永远不会从这里流出。"""

    url: str | None
    status: str
    info: dict[str, Any]


class ResolvedSong(NamedTuple):
    """已拉取详情并归一化的歌曲元数据。"""

    song_id: Any
    title: str
    artists: str
    album: str
    dur_str: str
    cover_url: str
    duration_ms: int


# --- 选曲归一化与四维确定性重排引擎（Pure Python，零词表、零硬编码角色名） ---

_CJK_VARIANT_TABLE = str.maketrans(
    {
        "馬": "马", "黒": "黑", "戀": "恋", "愛": "爱", "夢": "梦",
        "樂": "乐", "楽": "乐", "彈": "弹", "弾": "弹", "鍵": "键",
        "練": "练", "習": "习", "別": "别", "為": "为", "爲": "为",
        "聲": "声", "協": "协", "響": "响", "鳴": "鸣", "圓": "圆",
        "華": "华", "麗": "丽", "鋼": "钢", "師": "师", "風": "风",
        "雲": "云", "國": "国", "學": "学", "會": "会", "時": "时",
        "書": "书", "長": "长", "開": "开", "關": "关", "間": "间",
        "門": "门", "電": "电", "東": "东", "萬": "万", "與": "与",
        "無": "无", "來": "来", "見": "见", "說": "说", "説": "说",
        "語": "语", "詞": "词", "詩": "诗", "聽": "听", "聴": "听",
        "涙": "泪", "淚": "泪", "桜": "樱", "櫻": "樱", "龍": "龙",
        "竜": "龙", "號": "号", "選": "选", "錄": "录", "録": "录",
        "實": "实", "実": "实", "體": "体", "發": "发", "発": "发",
        "變": "变", "変": "变", "傳": "传", "伝": "传", "對": "对",
        "対": "对", "單": "单", "単": "单", "獨": "独", "輕": "轻",
        "軽": "轻", "遠": "远", "離": "离", "靜": "静", "題": "题",
        "顏": "颜", "顔": "颜", "願": "愿", "類": "类", "顯": "显",
        "顕": "显", "飛": "飞", "驚": "惊", "黃": "黄", "點": "点",
        "譜": "谱", "譯": "译", "訳": "译", "歲": "岁", "歳": "岁",
        "歸": "归", "帰": "归", "氣": "气", "気": "气", "繪": "绘",
        "絵": "绘", "續": "续", "続": "续", "絕": "绝", "絶": "绝",
        "紅": "红", "藍": "蓝", "葉": "叶", "廣": "广", "広": "广",
        "邊": "边", "辺": "边", "澤": "泽", "沢": "泽", "轉": "转",
        "転": "转", "殘": "残", "滿": "满", "満": "满", "溫": "温",
        "燈": "灯", "純": "纯", "現": "现", "場": "场", "劇": "剧",
        "終": "终", "舊": "旧", "覺": "觉", "覚": "觉", "觀": "观",
        "観": "观", "証": "证", "證": "证", "讓": "让", "譲": "让",
        "鐵": "铁", "鉄": "铁", "銀": "银", "鐘": "钟", "陰": "阴",
        "陽": "阳", "際": "际", "難": "难", "靈": "灵", "霊": "灵",
        "韻": "韵", "頭": "头", "鳥": "鸟", "鳳": "凤",
    }
)

_VERSION_SCRIPT_GROUPS: tuple[tuple[str, ...], ...] = (
    ("piano", "钢琴", "ピアノ"),
    ("instrumental", "inst", "纯音乐", "伴奏", "offvocal"),
    ("live", "现场", "ライブ"),
    ("acoustic", "不插电", "アコースティック"),
)
_VERSION_TAG_TO_GROUP: dict[str, tuple[str, ...]] = {
    tag: group for group in _VERSION_SCRIPT_GROUPS for tag in group
}

_PAREN_SEGMENT_RE = re.compile(r"\s*[\(\[【「『《][^()\[\]【】「」『』《》]*[\)\]】」』》]")
_COMPACT_STRIP_RE = re.compile(r"[\W_]+")
_TOKEN_SEGMENT_RE = re.compile(
    r"[a-z0-9\u00c0-\u024f\u0400-\u04ff]+|[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+"
)
_CJK_RUN_RE = re.compile(r"^[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+$")
_DIGITS_RE = re.compile(r"\d+")

TOP_PLAYABLE_FALLBACK_LIMIT = 3
MAX_CANDIDATE_POOL_SIZE = 25


class SongCandidateMeta(NamedTuple):
    """兼容 /cloudsearch (ar/al/alia/tns/dt) 与 /search 的统一候选元数据。"""

    raw: dict[str, Any]
    song_id: Any
    title: str
    title_aliases: tuple[str, ...]
    artist_names: tuple[str, ...]
    artist_aliases: tuple[str, ...]
    album_name: str
    album_aliases: tuple[str, ...]
    duration_ms: int
    raw_rank: int

    @property
    def artists_display(self) -> str:
        return " / ".join(self.artist_names) if self.artist_names else "未知歌手"

    @property
    def album_display(self) -> str:
        return self.album_name or "未知专辑"

    @property
    def dur_str(self) -> str:
        return _format_duration(self.duration_ms)


class RankedCandidate(NamedTuple):
    """四维重排引擎输出的候选评分明细。"""

    meta: SongCandidateMeta
    score: float
    title_score: float
    artist_score: float
    version_score: float
    rank_score: float
    title_matched: bool
    artist_matched: bool
    version_matched: bool
    cross_script_relaxed: bool
    eligible: bool


def _norm_text(text: Any) -> str:
    """NFKC 归一化 + 小写 + 简繁/日新字体单字折叠。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    return unicodedata.normalize("NFKC", raw).lower().translate(_CJK_VARIANT_TABLE)


def _compact_text(normed: str) -> str:
    """移除空白、标点与下划线。"""
    return _COMPACT_STRIP_RE.sub("", normed) if normed else ""


def _strip_parens(normed: str) -> str:
    """剥离括号副标题（如 '(Piano Version)'），剥离后为空则回退原串。"""
    stripped = normed
    for _ in range(3):
        nxt = _PAREN_SEGMENT_RE.sub(" ", stripped).strip()
        if nxt == stripped:
            break
        stripped = nxt
    return stripped or normed


def _extract_match_tokens(normed: str) -> list[str]:
    """拉丁/数字按整词切分，CJK/假名按字符 bigram（单字保留原字）切分。"""
    tokens: list[str] = []
    for seg in _TOKEN_SEGMENT_RE.findall(normed):
        if _CJK_RUN_RE.match(seg):
            if len(seg) == 1:
                tokens.append(seg)
            else:
                for i in range(len(seg) - 1):
                    tokens.append(seg[i : i + 2])
        else:
            tokens.append(seg)
    return tokens


def _script_flags(text: str) -> tuple[bool, bool, bool, bool, bool]:
    """基于 Unicode 区块返回 (has_han, has_kana, has_latin, has_hangul, has_cyrillic)。"""
    has_han = has_kana = has_latin = has_hangul = has_cyrillic = False
    for ch in text:
        cp = ord(ch)
        if 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF:
            has_han = True
        elif 0x3040 <= cp <= 0x30FF:
            has_kana = True
        elif (
            0x0041 <= cp <= 0x005A
            or 0x0061 <= cp <= 0x007A
            or 0x00C0 <= cp <= 0x024F
        ):
            has_latin = True
        elif 0xAC00 <= cp <= 0xD7AF or 0x1100 <= cp <= 0x11FF:
            has_hangul = True
        elif 0x0400 <= cp <= 0x04FF:
            has_cyrillic = True
    return has_han, has_kana, has_latin, has_hangul, has_cyrillic


def _is_cross_script_title_pair(query_title: str, cand_title: str) -> bool:
    """纯结构 Unicode 文字体系判定：全中文查询对日假名/拉丁/韩文/西里尔原题放行。"""
    q_core = _strip_parens(_norm_text(query_title))
    c_core = _strip_parens(_norm_text(cand_title))
    if not q_core or not c_core:
        return False

    q_han, q_kana, q_latin, q_hangul, q_cyr = _script_flags(q_core)
    if not (q_han and not q_kana and not q_latin and not q_hangul and not q_cyr):
        return False

    c_han, c_kana, c_latin, c_hangul, c_cyr = _script_flags(c_core)
    cand_is_foreign = c_kana or c_hangul or c_cyr or (c_latin and not c_han)
    if not cand_is_foreign:
        return False

    q_nums = set(_DIGITS_RE.findall(q_core))
    if q_nums:
        c_nums = set(_DIGITS_RE.findall(_norm_text(cand_title)))
        if not (q_nums & c_nums):
            return False
    return True


def _clean_str_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for item in values:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def _extract_candidate_meta(song: dict[str, Any], raw_rank: int) -> SongCandidateMeta:
    """从 /cloudsearch 或 /search 候选 dict 提取统一元数据。"""
    title = str(song.get("name") or "").strip()
    title_aliases = list(
        dict.fromkeys(
            _clean_str_list(song.get("alia"))
            + _clean_str_list(song.get("alias"))
            + _clean_str_list(song.get("tns"))
            + _clean_str_list(song.get("transNames"))
        )
    )

    raw_artists = _as_list(song.get("ar")) or _as_list(song.get("artists"))
    artist_names: list[str] = []
    artist_aliases: list[str] = []
    for artist_obj in raw_artists:
        if not isinstance(artist_obj, dict):
            continue
        name = str(artist_obj.get("name") or "").strip()
        if name:
            artist_names.append(name)
        artist_aliases.extend(_clean_str_list(artist_obj.get("alias")))
        artist_aliases.extend(_clean_str_list(artist_obj.get("alia")))
        artist_aliases.extend(_clean_str_list(artist_obj.get("tns")))
        artist_aliases.extend(_clean_str_list(artist_obj.get("transNames")))

    album_obj = _as_dict(song.get("al")) or _as_dict(song.get("album"))
    album_name = str(album_obj.get("name") or "").strip()
    album_aliases = list(
        dict.fromkeys(
            _clean_str_list(album_obj.get("alias"))
            + _clean_str_list(album_obj.get("alia"))
            + _clean_str_list(album_obj.get("tns"))
            + _clean_str_list(album_obj.get("transNames"))
        )
    )
    raw_dt = song.get("dt") if song.get("dt") is not None else song.get("duration")

    return SongCandidateMeta(
        raw=song,
        song_id=song.get("id"),
        title=title,
        title_aliases=tuple(title_aliases),
        artist_names=tuple(dict.fromkeys(artist_names)),
        artist_aliases=tuple(dict.fromkeys(artist_aliases)),
        album_name=album_name,
        album_aliases=tuple(album_aliases),
        duration_ms=max(0, _as_int(raw_dt, 0)),
        raw_rank=raw_rank,
    )


def _score_title_against_variant(
    q_norm: str,
    q_compact: str,
    q_core_compact: str,
    q_tokens: Sequence[str],
    variant_text: str,
    *,
    is_primary: bool,
) -> tuple[float, bool]:
    v_norm = _norm_text(variant_text)
    v_full = _compact_text(v_norm)
    if not v_full:
        return -60.0, False
    v_core = _compact_text(_strip_parens(v_norm))

    if q_compact == v_full:
        return (50.0 if is_primary else 48.0), True
    if q_compact == v_core or (q_core_compact and q_core_compact == v_core):
        return (46.0 if is_primary else 44.0), True
    if len(q_compact) >= 2 and q_compact in v_full:
        return (36.0 if is_primary else 34.0), True
    if len(v_core) >= 2 and v_core in q_compact:
        ratio = len(v_core) / max(1, len(q_compact))
        if ratio >= 0.20:
            return 25.0 * ratio, True

    if not q_tokens:
        return -60.0, False
    v_tokens = set(_extract_match_tokens(v_norm))
    if not v_tokens:
        return -60.0, False

    matched = sum(1 for tok in q_tokens if tok in v_tokens)
    recall = matched / len(q_tokens)
    if recall >= 1.0:
        return (28.0 if is_primary else 26.0), True
    if recall >= 0.20:
        return 25.0 * recall, True
    return -60.0, False


def _compute_title_score(query_title: str, meta: SongCandidateMeta) -> tuple[float, bool]:
    """维度 A：标题 / 别名 / 译名匹配分（-60 .. +50）。"""
    q_norm = _norm_text(query_title)
    q_compact = _compact_text(q_norm)
    if not q_compact:
        return 0.0, True
    q_core_compact = _compact_text(_strip_parens(q_norm))
    q_tokens = _extract_match_tokens(q_norm)

    best_score, best_matched = _score_title_against_variant(
        q_norm, q_compact, q_core_compact, q_tokens, meta.title, is_primary=True
    )
    for alias in meta.title_aliases:
        s, m = _score_title_against_variant(
            q_norm, q_compact, q_core_compact, q_tokens, alias, is_primary=False
        )
        if (m and not best_matched) or (m == best_matched and s > best_score):
            best_score, best_matched = s, m
    return best_score, best_matched


def _compute_artist_score(query_artist: str, meta: SongCandidateMeta) -> tuple[float, bool]:
    """维度 B：歌手 / 演奏者 / 别名 / 专辑匹配分（-35 .. +45）。"""
    qa_norm = _norm_text(query_artist)
    qa_compact = _compact_text(qa_norm)
    if not qa_compact:
        return 0.0, False

    artist_fields = [
        _compact_text(_norm_text(x))
        for x in (*meta.artist_names, *meta.artist_aliases)
        if _compact_text(_norm_text(x))
    ]
    for field in artist_fields:
        if qa_compact == field:
            return 45.0, True

    for field in artist_fields:
        if len(qa_compact) >= 2 and (
            qa_compact in field or (len(field) >= 2 and field in qa_compact)
        ):
            return 35.0, True

    qa_tokens = _extract_match_tokens(qa_norm)
    if len(qa_tokens) >= 2 and artist_fields:
        combined_tokens = set(
            _extract_match_tokens(
                " ".join(_norm_text(x) for x in (*meta.artist_names, *meta.artist_aliases))
            )
        )
        if all(tok in combined_tokens for tok in qa_tokens):
            return 35.0, True

    album_fields = [
        _compact_text(_norm_text(x)) for x in (meta.album_name, *meta.album_aliases)
    ]
    for field in album_fields:
        if field and len(qa_compact) >= 2 and (
            qa_compact in field or (len(field) >= 2 and field in qa_compact)
        ):
            return 28.0, True

    return -35.0, False


def _match_version_token_in_pool(token_compact: str, pool_compact: str) -> bool:
    if not token_compact or not pool_compact:
        return False
    if token_compact in pool_compact:
        return True
    group = _VERSION_TAG_TO_GROUP.get(token_compact)
    if group:
        return any(variant in pool_compact for variant in group)
    return False


def _compute_version_score(query_version: str, meta: SongCandidateMeta) -> tuple[float, bool]:
    """维度 C：版本 / 编曲结构化匹配分（-12 .. +25）。"""
    qv_norm = _norm_text(query_version)
    qv_compact = _compact_text(qv_norm)
    if not qv_compact:
        return 0.0, False

    meta_texts = [meta.title, *meta.title_aliases, meta.album_name, *meta.album_aliases]
    pool_compact = " ".join(_compact_text(_norm_text(t)) for t in meta_texts if t)
    if not pool_compact:
        return -12.0, False

    if _match_version_token_in_pool(qv_compact, pool_compact):
        return 25.0, True

    part_compacts = [
        _compact_text(p)
        for p in re.split(r"[\s/+,_-]+", qv_norm)
        if _compact_text(p)
    ]
    if len(part_compacts) >= 2:
        hits = sum(
            1 for p in part_compacts if _match_version_token_in_pool(p, pool_compact)
        )
        if hits == len(part_compacts):
            return 25.0, True
        if hits / len(part_compacts) >= 0.5:
            return 12.0, True

    return -12.0, False


def _compute_mixed_query_bonus(
    song_name: str,
    meta: SongCandidateMeta,
    *,
    has_artist: bool,
    has_version: bool,
) -> tuple[float, str]:
    """旧式混合串兼容：artist 为空且 song_name 含空格多 token 时，将剩余 token 匹配歌手/专辑加分。"""
    if has_artist:
        return 0.0, ""
    raw_parts = [p for p in re.split(r"\s+", song_name.strip()) if p]
    if len(raw_parts) < 2:
        return 0.0, ""

    title_texts = [meta.title, *meta.title_aliases]
    title_compact_joined = " ".join(
        _compact_text(_norm_text(t)) for t in title_texts if t
    )
    artist_album_fields = [
        _compact_text(_norm_text(x))
        for x in (
            *meta.artist_names,
            *meta.artist_aliases,
            meta.album_name,
            *meta.album_aliases,
        )
        if x
    ]
    meta_pool_compact = " ".join(
        _compact_text(_norm_text(x))
        for x in (meta.title, *meta.title_aliases, meta.album_name, *meta.album_aliases)
        if x
    )

    title_tokens = set(
        _extract_match_tokens(" ".join(_norm_text(t) for t in title_texts))
    )
    meta_hits = 0
    unmatched_count = 0
    matched_meta_indices: set[int] = set()
    for idx, part in enumerate(raw_parts):
        pc = _compact_text(_norm_text(part))
        if not pc:
            continue
        in_title = pc in title_compact_joined if len(pc) >= 2 else pc in title_tokens
        if in_title:
            continue
        unmatched_count += 1
        matched_artist_album = any(
            (len(pc) >= 2 and pc in field) or (len(field) >= 2 and field in pc)
            for field in artist_album_fields
        )
        matched_version = (
            not has_version
            and pc in _VERSION_TAG_TO_GROUP
            and _match_version_token_in_pool(pc, meta_pool_compact)
        )
        if matched_artist_album or matched_version:
            meta_hits += 1
            matched_meta_indices.add(idx)

    if meta_hits == 0 or unmatched_count == 0:
        return 0.0, ""

    bonus = 25.0 * (meta_hits / unmatched_count)
    remaining_title_parts = [
        part for idx, part in enumerate(raw_parts) if idx not in matched_meta_indices
    ]
    refined_title = " ".join(remaining_title_parts) if remaining_title_parts else ""
    return bonus, refined_title


def rank_song_candidates(
    raw_songs: Sequence[dict[str, Any]],
    *,
    song_name: str = "",
    artist: str = "",
    version: str = "",
    strict_match: bool = False,
    discovery_mode: bool = False,
) -> list[RankedCandidate]:
    """四维确定性候选重排（标题 + 歌手/专辑 + 版本 + 热度）。"""
    cleaned_title = str(song_name or "").strip()
    cleaned_artist = str(artist or "").strip()
    cleaned_version = str(version or "").strip()

    has_artist = bool(cleaned_artist)
    has_version = bool(cleaned_version)
    effective_discovery = (
        bool(discovery_mode)
        or not cleaned_title
        or (
            has_artist
            and _compact_text(_norm_text(cleaned_title))
            == _compact_text(_norm_text(cleaned_artist))
        )
    )

    metas = [
        _extract_candidate_meta(song, idx)
        for idx, song in enumerate(raw_songs)
        if isinstance(song, dict) and song.get("id") is not None
    ]
    total = max(1, len(metas))
    rank_weight = 12.0 if (not has_artist and not has_version) else 5.0

    ranked: list[RankedCandidate] = []
    for meta in metas:
        artist_score, artist_matched = (
            _compute_artist_score(cleaned_artist, meta) if has_artist else (0.0, False)
        )
        version_score, version_matched = (
            _compute_version_score(cleaned_version, meta)
            if has_version
            else (0.0, False)
        )

        mixed_bonus = 0.0
        title_query = cleaned_title
        if not effective_discovery and not has_artist and cleaned_title:
            mixed_bonus, refined_title = _compute_mixed_query_bonus(
                cleaned_title, meta, has_artist=has_artist, has_version=has_version
            )
            if refined_title:
                title_query = refined_title

        cross_script_relaxed = False
        if effective_discovery:
            if cleaned_title:
                raw_t_score, _ = _compute_title_score(cleaned_title, meta)
                title_score = max(0.0, min(6.0, raw_t_score * 0.12))
            else:
                title_score = 0.0
            title_matched = True
        else:
            title_score, title_matched = _compute_title_score(title_query, meta)
            if (
                not title_matched
                and has_artist
                and artist_matched
                and not strict_match
                and _is_cross_script_title_pair(cleaned_title, meta.title)
            ):
                title_matched = True
                cross_script_relaxed = True
                title_score = 0.0

        rank_score = rank_weight * (1.0 - meta.raw_rank / total)
        total_score = (
            title_score + artist_score + mixed_bonus + version_score + rank_score
        )

        eligible = title_matched
        if has_artist and not artist_matched:
            eligible = False
        if strict_match and has_version and not version_matched:
            eligible = False

        ranked.append(
            RankedCandidate(
                meta=meta,
                score=total_score,
                title_score=title_score,
                artist_score=artist_score + mixed_bonus,
                version_score=version_score,
                rank_score=rank_score,
                title_matched=title_matched,
                artist_matched=artist_matched,
                version_matched=version_matched,
                cross_script_relaxed=cross_script_relaxed,
                eligible=eligible,
            )
        )

    ranked.sort(key=lambda item: (-item.score, item.meta.raw_rank))
    return ranked


def _format_candidate_list(
    candidates: Sequence[RankedCandidate], limit: int = 5
) -> str:
    lines: list[str] = []
    for idx, item in enumerate(candidates[:limit], 1):
        meta = item.meta
        lines.append(
            f"{idx}. 《{meta.title}》- {meta.artists_display}（专辑：{meta.album_display}）[{meta.dur_str}]"
        )
    return "\n".join(lines)


def _is_trial(info: dict[str, Any]) -> bool:
    """freeTrialInfo 是"非空且不为字符串 null"时才视为试听片段。

    空对象 {} / 空数组 [] / None / "null" 都表示可放整首，不能判成试听。
    """
    value = info.get("freeTrialInfo")
    return bool(value) and value != "null"


def _is_truncated(info: dict[str, Any], duration_ms: int) -> bool:
    """兜底：响应带 time 且明显短于 dt（容差 max(2s, 2%)）即为残片/试听。

    服务端试听长度会在 45s/30s 之间漂移，也可能返回 freeTrialInfo 为空的残片，
    所以即便 freeTrialInfo 为空，也不能只凭它判定为整首。
    """
    info_time = _as_int(info.get("time"))
    duration_ms = _as_int(duration_ms)
    if not duration_ms or not info_time:
        return False
    return info_time < duration_ms - max(2000, duration_ms * 0.02)


# --- 解灰预算 ---
# 解灰是重活（换音源、可能较慢），单独给 30s 且单次读 15s；整段取流再封顶 40s，
# 避免"官方三档超时 + 解灰超时"叠加成几十秒静默。
UNBLOCK_TIMEOUT = aiohttp.ClientTimeout(total=30, sock_read=15)
AUDIO_TOTAL_BUDGET = 40


# --- Helpers ---
def _find_ffmpeg() -> str | None:
    """
    Try to locate the ffmpeg executable.
    Returns the absolute path or None.
    """
    # 1. Standard PATH lookup
    path = shutil.which("ffmpeg")
    if path:
        return path

    # 2. Common Windows install locations
    candidates = [
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
        r"C:\Users\Administrator\ffmpeg\bin\ffmpeg.exe",
        r"C:\Windows\ffmpeg\bin\ffmpeg.exe",
    ]
    # Also try the current working directory / project root
    candidates.append(os.path.join(os.getcwd(), "ffmpeg", "bin", "ffmpeg.exe"))

    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate

    # 3. Fallback: try subprocess to resolve via the shell
    try:
        proc = subprocess.run(
            ["ffmpeg", "-version"],
            capture_output=True,
            timeout=5,
        )
        if proc.returncode == 0:
            # It worked; the binary is somewhere in the system PATH
            # but not visible to shutil.which in this context.
            # Return "ffmpeg" so that subsequent subprocess calls still work
            return "ffmpeg"
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    return None


# --- API Wrapper ---
class NeteaseMusicAPI:
    """
    A wrapper for the NeteaseCloudMusicApi to simplify interactions.
    Encapsulates API calls for searching, getting details, and fetching audio URLs.
    """
    QUALITY_LABELS = {
        "standard": "标准",
        "higher": "较高",
        "exhigh": "极高",
        "lossless": "无损",
        "hires": "Hi-Res高清",
        "jyeffect": "高清臻音",
        "dolby": "杜比全景声",
        "vivid": "臻音全景声",
        "jymaster": "超清母带",
        "sky": "沉浸环绕声",
    }

    @classmethod
    def normalize_quality(cls, quality: str) -> str:
        value = str(quality).strip().casefold()
        aliases = {
            "hi-res": "hires",
            "hi-res 高清": "hires",
            "高解析度无损": "hires",
            "hq": "exhigh",
            "sq": "lossless",
            "spatial audio": "jyeffect",
            "dolby atmos": "dolby",
            "audio vivid": "vivid",
            "master": "jymaster",
            "surround audio": "sky",
        }
        if value in aliases:
            return aliases[value]
        for code, label in cls.QUALITY_LABELS.items():
            if value in (code, label.casefold()):
                return code
        raise ValueError(f"不支持的音质：{quality}")

    @classmethod
    def quality_label(cls, quality: str) -> str:
        return cls.QUALITY_LABELS[cls.normalize_quality(quality)]

    @classmethod
    def quality_candidates(cls, quality: str) -> list[str]:
        selected = cls.normalize_quality(quality)
        ordinary = ["hires", "lossless", "exhigh", "higher", "standard"]
        if selected in ordinary:
            return ordinary[ordinary.index(selected):]
        # Immersive/effect formats are alternatives, not a strict quality ladder.
        return [selected] + ordinary

    def __init__(
        self,
        api_url: str,
        session: aiohttp.ClientSession | None = None,
        session_getter: Callable[[], Awaitable[aiohttp.ClientSession]] | None = None,
    ):
        self.base_url = str(api_url or "http://127.0.0.1:3000").rstrip("/")
        self._session = session
        self._session_getter = session_getter

    async def _get_session(self) -> aiohttp.ClientSession:
        """Resolve an open aiohttp.ClientSession lazily on the async path."""
        if self._session is not None and not self._session.closed:
            return self._session
        if self._session_getter is not None:
            return await self._session_getter()
        raise RuntimeError("HTTP session is not initialized")

    async def _fetch_search_endpoint(
        self, session: aiohttp.ClientSession, url: str
    ) -> tuple[bool, list[dict[str, Any]]]:
        async with session.get(url, timeout=DEFAULT_REQUEST_TIMEOUT) as r:
            r.raise_for_status()
            data = _as_dict(await r.json())
            if not data:
                return False, []
            code = data.get("code")
            if code is not None and code != 200:
                return False, []
            result = data.get("result")
            if not isinstance(result, dict):
                return False, []
            raw_songs = result.get("songs")
            if raw_songs is None:
                return ("songCount" in result), []
            if not isinstance(raw_songs, list):
                return False, []
            return True, [song for song in raw_songs if isinstance(song, dict)]

    async def search_songs(self, keyword: str, limit: int) -> list[dict[str, Any]]:
        """Search for songs by keyword, preferring /cloudsearch with silent /search fallback."""
        session = await self._get_session()
        encoded = urllib.parse.quote(keyword)
        safe_limit = max(1, int(limit))
        cloud_url = f"{self.base_url}/cloudsearch?keywords={encoded}&limit={safe_limit}&type=1"
        legacy_url = f"{self.base_url}/search?keywords={encoded}&limit={safe_limit}&type=1"
        try:
            ok, songs = await self._fetch_search_endpoint(session, cloud_url)
            if ok:
                return songs
            logger.warning("[search_songs] /cloudsearch 返回格式异常，无感降级 /search")
        except Exception as e:
            logger.warning("[search_songs] /cloudsearch 失败，无感降级 /search: %s", _err_brief(e))
        _, fallback_songs = await self._fetch_search_endpoint(session, legacy_url)
        return fallback_songs

    async def get_song_details(self, song_id: int) -> dict[str, Any] | None:
        """Get detailed information for a single song."""
        session = await self._get_session()
        url = f"{self.base_url}/song/detail?ids={urllib.parse.quote(str(song_id), safe='')}"
        async with session.get(url, timeout=DEFAULT_REQUEST_TIMEOUT) as r:
            r.raise_for_status()
            data = _as_dict(await r.json())
            song = _first_dict(data.get("songs"))
            return song or None

    def _audio_result(self, song_id: int, status: str, info: dict[str, Any] | None, src: str) -> AudioResult:
        """统一收口：只有 status == "ok" 才带 url，其余一律 url=None。"""
        info = info or {}
        url = info.get("url") if status == "ok" else None
        logger.info(
            f"[get_audio_url] song={song_id} status={status} level={info.get('level')} "
            f"type={info.get('type')} time={info.get('time')} "
            f"freeTrial={info.get('freeTrialInfo')} src={src}"
        )
        return AudioResult(url=url, status=status, info=info)

    async def get_audio_url(self, song_id: int, quality: str, cookie: str = "",
                            duration_ms: int = 0) -> AudioResult:
        """取流入口：整段套 AUDIO_TOTAL_BUDGET 总闸，超时按上游不可用处理。"""
        try:
            return await asyncio.wait_for(
                self._probe_audio(song_id, quality, cookie, duration_ms),
                timeout=AUDIO_TOTAL_BUDGET,
            )
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(f"[get_audio_url] song={song_id} 取流总预算 {AUDIO_TOTAL_BUDGET}s 用尽")
            return self._audio_result(song_id, "upstream_error", {}, "budget")

    async def _probe_audio(self, song_id: int, quality: str, cookie: str = "",
                           duration_ms: int = 0) -> AudioResult:
        """获取播放 URL：官方音源优先，只有遇到试听时才用解灰(unblock)尝试补全整首。

        返回 AudioResult(url, status, info)，status 取值：
        ok / trial_only / unblock_failed / paid_album / no_copyright / upstream_error。
        试听片段与残片只做记录，绝不作为结果返回。

        Cookie 一律走 HTTP Header（见 _cookie_headers），不再拼进查询串：
        查询串会进日志、进缓存键，等于把用户凭据写出去。
        """
        session = await self._get_session()
        headers = _cookie_headers(cookie)
        clean_quality = str(quality or "").strip() or "exhigh"
        try:
            qualities_to_try = self.quality_candidates(clean_quality)
        except ValueError:
            # 配置里写了不认识的音质：退回旧的固定阶梯，不让整条取流挂掉
            logger.warning(f"[get_audio_url] 未知音质 {clean_quality!r}，按 exhigh 阶梯降级")
            qualities_to_try = list(dict.fromkeys(["exhigh", "higher", "standard"]))
        sid = urllib.parse.quote(str(song_id), safe="")

        trial_info: dict[str, Any] = {}
        last_info: dict[str, Any] = {}
        got_response = False
        no_resource = False
        paid_album = False
        duration_ms = _as_int(duration_ms)

        for q in qualities_to_try:
            q_enc = urllib.parse.quote(q, safe="")
            url = f"{self.base_url}/song/url/v1?id={sid}&level={q_enc}"
            try:
                async with session.get(url, headers=headers, timeout=DEFAULT_REQUEST_TIMEOUT) as r:
                    if r.status in (400, 403, 404):
                        # 该档位被拒（多为超级音质需要更高权限）：服务在线，只是这档不可用
                        got_response = True
                        continue
                    r.raise_for_status()
                    info = _first_dict(_as_dict(await r.json()).get("data"))
            except Exception as e:  # 单档失败不影响其它档
                # 只记类型/状态码：异常字符串里可能带完整 URL（含 cookie）
                logger.warning(f"[get_audio_url] official level={q} failed: {_err_brief(e)}")
                continue
            got_response = True
            last_info = info
            if not info.get("url") and info.get("proxyUrl"):
                # ENABLE_PROXY 场景下 url 可能为空，真实地址在 proxyUrl
                info = dict(info)
                info["url"] = info["proxyUrl"]
            if not info.get("url"):
                if info.get("fee") == 4:
                    paid_album = True
                elif info.get("code") == 404:
                    no_resource = True
                continue
            if _is_trial(info) or _is_truncated(info, duration_ms):
                trial_info = trial_info or info
                continue
            return self._audio_result(song_id, "ok", info, f"official:{q}")

        # 官方三档全部请求失败（服务没起、端口错、网关拒绝）：直接判上游不可用。
        # 绝不再发解灰请求——否则最坏要等三档超时 + 解灰超时，用户面对几十秒静默。
        if not got_response:
            return self._audio_result(song_id, "upstream_error", {}, "none")

        # 三档都能响应但拿不到整首 -> 解灰补全整首（官方返回的试听地址不落兜底）
        try:
            uurl = f"{self.base_url}/song/url/v1?id={sid}&level=exhigh&unblock=true"
            async with session.get(uurl, headers=headers, timeout=UNBLOCK_TIMEOUT) as r:
                r.raise_for_status()
                uinfo = _first_dict(_as_dict(await r.json()).get("data"))
            if not uinfo.get("url") and uinfo.get("proxyUrl"):
                uinfo = dict(uinfo)
                uinfo["url"] = uinfo["proxyUrl"]
            dt = duration_ms or _as_int(trial_info.get("dt")) or _as_int(last_info.get("dt"))
            u_time = _as_int(uinfo.get("time"))
            # 解灰成功判定：freeTrialInfo 为空，且（若有 time）不能明显短于 dt；
            # 该服务端解灰成功时往往不返回 time，此时跳过 time 检查。
            if uinfo.get("url") and not _is_trial(uinfo) and not _is_truncated(uinfo, dt):
                uinfo = dict(uinfo)
                # 解灰来源的 level/type 只是服务端回显（实测会给 exhigh/flac 却回 320k mp3），
                # 卡片上标注来源，不冒充"实际音质"
                uinfo["_card_level"] = "解灰"
                return self._audio_result(song_id, "ok", uinfo, "unblock:exhigh")
            logger.warning(
                f"[get_audio_url] unblock incomplete: song={song_id} has_url={bool(uinfo.get('url'))} "
                f"time={u_time} dt={dt} freeTrial={uinfo.get('freeTrialInfo')}"
            )
        except Exception as e:
            logger.warning(f"[get_audio_url] unblock failed: {_err_brief(e)}")

        if paid_album:
            return self._audio_result(song_id, "paid_album", last_info, "none")
        if trial_info:
            return self._audio_result(song_id, "trial_only", trial_info, "none")
        if no_resource:
            return self._audio_result(song_id, "no_copyright", last_info, "none")
        # 到这里说明官方接口能正常响应，只是拿不到整首（含解灰失败）
        return self._audio_result(song_id, "unblock_failed", last_info, "none")

    async def download_image(self, url: str) -> bytes | None:
        """Download image data from a URL."""
        if not url:
            return None
        session = await self._get_session()
        async with session.get(url, timeout=DEFAULT_REQUEST_TIMEOUT) as r:
            if r.status == 200:
                return await r.read()
        return None


# --- Main Plugin Class ---
class Main(star.Star):
    """
    A cat-maid themed Netease Music plugin that allows users to search for,
    select, and play songs directly in the chat.
    """
    def __init__(self, context, config: dict[str, Any] | None = None):
        super().__init__(context)
        self.config = config or {}
        self.config.setdefault("api_url", "http://127.0.0.1:3000")
        self.config.setdefault("quality", "exhigh")
        self.config.setdefault("search_limit", 5)
        # 仅新增这一行配置初始化
        self.config.setdefault("cookie", "")
        self.waiting_users: dict[tuple[str, str], dict[str, Any]] = {}
        self.song_cache: dict[str, list[dict[str, Any]]] = {}
        self._cache_seq: int = 0

        # Lazily create ClientSession on async paths to avoid sync-init loop warnings.
        self.http_session: aiohttp.ClientSession | None = None
        self.api = NeteaseMusicAPI(self.config["api_url"], session_getter=self._ensure_session)

        # Ensure ffmpeg is discoverable for Record components
        self._ffmpeg_path = _find_ffmpeg()
        if self._ffmpeg_path:
            ffmpeg_dir = os.path.dirname(self._ffmpeg_path)
            # _find_ffmpeg 在只靠 subprocess 探到时返回裸命令名 "ffmpeg"，
            # dirname 为空；此时不要往 PATH 头部塞空串（POSIX 上等于把当前目录
            # 加进 PATH，既不生效也不安全）。
            current_path = os.environ.get("PATH", "")
            if ffmpeg_dir and ffmpeg_dir not in current_path.split(os.pathsep):
                os.environ["PATH"] = ffmpeg_dir + os.pathsep + current_path
                logger.info(f"Netease Music plugin: Added ffmpeg directory to PATH: {ffmpeg_dir}")
        else:
            logger.warning("Netease Music plugin: ffmpeg not found in PATH. Record (voice) may fail.")

        self.cleanup_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()

    def _spawn_bg_task(self, coro: Awaitable[Any], *, name: str = "") -> asyncio.Task:
        """Spawn a tracked background delivery task cleaned up automatically on completion/terminate."""
        if not hasattr(self, "_bg_tasks") or self._bg_tasks is None:
            self._bg_tasks = set()
        task = asyncio.create_task(coro, name=name or None)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _get_search_limit(self) -> int:
        return max(1, min(50, _as_int(self.config.get("search_limit", 5), 5)))

    async def _ensure_session(self) -> aiohttp.ClientSession:
        """Create and reuse an aiohttp.ClientSession safely inside an event loop."""
        if self.http_session is None or self.http_session.closed:
            self.http_session = aiohttp.ClientSession(timeout=DEFAULT_REQUEST_TIMEOUT)
        return self.http_session

    @staticmethod
    def _selection_key(event: AstrMessageEvent) -> tuple[str, str]:
        """Build a per-sender selection key so group members cannot hijack each other."""
        session_id = str(event.get_session_id())
        get_sender = getattr(event, "get_sender_id", None)
        sender_id = get_sender() if callable(get_sender) else None
        return (session_id, "" if sender_id is None else str(sender_id))

    def _build_cache_key(self, selection_key: tuple[str, str]) -> str:
        """Build a unique, collision-free cache key scoped to (session_id, sender_id)."""
        self._cache_seq += 1
        session_id, sender_id = selection_key
        safe_session = urllib.parse.quote(session_id, safe="")
        safe_sender = urllib.parse.quote(sender_id, safe="")
        return f"{safe_session}:{safe_sender}:{int(time.time())}:{self._cache_seq}"

    # --- Lifecycle Hooks ---

    async def initialize(self):
        """Starts the background cleanup task when the plugin is activated."""
        await self._ensure_session()
        self.cleanup_task = asyncio.create_task(self._periodic_cleanup())
        logger.info("Netease Music plugin: Background cleanup task started.")

    async def terminate(self):
        """Cleans up resources when the plugin is unloaded."""
        if self.cleanup_task and not self.cleanup_task.done():
            self.cleanup_task.cancel()
            try:
                await self.cleanup_task
            except asyncio.CancelledError:
                logger.info("Netease Music plugin: Background cleanup task cancelled.")
        self.waiting_users.clear()
        self.song_cache.clear()
        self.cleanup_task = None

        bg_tasks = list(getattr(self, "_bg_tasks", ()) or ())
        for task in bg_tasks:
            if not task.done():
                task.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
            if hasattr(self, "_bg_tasks") and self._bg_tasks is not None:
                self._bg_tasks.clear()

        if self.http_session is not None:
            session = self.http_session
            self.http_session = None
            if not session.closed:
                await session.close()
                logger.info("Netease Music plugin: HTTP session closed.")

    def _cleanup_expired_sessions(self, now: float | None = None) -> int:
        """Remove expired per-sender waiting entries and their cached song lists."""
        current = time.time() if now is None else now
        expired_sessions = [
            (selection_key, user_session.get("key"))
            for selection_key, user_session in list(self.waiting_users.items())
            if user_session.get("expire", 0) < current
        ]

        if expired_sessions:
            logger.info(f"Netease Music plugin: Cleaning up {len(expired_sessions)} expired session(s).")
            for selection_key, cache_key in expired_sessions:
                self.waiting_users.pop(selection_key, None)
                if cache_key:
                    self.song_cache.pop(cache_key, None)
        return len(expired_sessions)

    async def _periodic_cleanup(self):
        """A background task that runs periodically to clean up expired sessions."""
        while True:
            await asyncio.sleep(60)  # Run every 60 seconds
            self._cleanup_expired_sessions()


    # --- Event Handlers ---

    @filter.command("点歌", alias={"music", "听歌", "网易云"})
    async def cmd_handler(self, event: AstrMessageEvent, keyword: GreedyStr = ""):
        """Handles the '/点歌' command."""
        cleaned = str(keyword or "").strip()
        if not cleaned:
            await event.send(MessageChain([Plain("主人，请告诉我您想听什么歌喵~ 例如：/点歌 Lemon")]))
            return
        await self.search_and_show(event, cleaned)

    @filter.regex(r"(?i)^(来.?一首|播放|听.?听|点歌|唱.?一首|来.?首)\s*([^\s].+?)(的歌|的歌曲|的音乐|歌|曲)?$")
    async def natural_language_handler(self, event: AstrMessageEvent):
        """Handles song requests in natural language."""
        match = re.search(r"(?i)^(来.?一首|播放|听.?听|点歌|唱.?一首|来.?首)\s*([^\s].+?)(的歌|的歌曲|的音乐|歌|曲)?$", event.message_str)
        if match:
            keyword = match.group(2).strip()
            if keyword:
                event.stop_event()
                await self.search_and_show(event, keyword)

    @filter.regex(r"^\d+$", priority=999)
    async def number_selection_handler(self, event: AstrMessageEvent):
        """Handles user's numeric choice from the search results."""
        selection_key = self._selection_key(event)
        user_session = self.waiting_users.get(selection_key)
        if user_session is None:
            return

        if time.time() > user_session["expire"]:
            self.waiting_users.pop(selection_key, None)
            self.song_cache.pop(user_session["key"], None)
            return

        try:
            num = int(event.message_str.strip())
        except ValueError:
            return

        cache_key = str(user_session.get("key") or "")
        cached_songs = self.song_cache.get(cache_key)
        max_choice = len(cached_songs) if isinstance(cached_songs, list) else self._get_search_limit()
        if not (1 <= num <= max_choice):
            return

        event.stop_event()

        # Fix: 先清掉 waiting_users，防止平台重试/重复事件导致重复发消息
        self.waiting_users.pop(selection_key, None)

        await self.play_selected_song(event, cache_key, num)

    # --- Core Logic ---

    async def search_and_show(self, event: AstrMessageEvent, keyword: str):
        """Searches for songs and displays the results to the user."""
        try:
            songs = await self.api.search_songs(keyword, self._get_search_limit())
        except Exception as e:
            logger.error(f"Netease Music plugin: API search failed. Error: {_err_brief(e)}")
            await event.send(MessageChain([Plain("呜喵...和音乐服务器的连接断掉了...主人，请检查一下API服务是否正常运行喵？")]))
            return

        if not songs:
            await event.send(MessageChain([Plain(f"对不起主人...我...我没能找到「{keyword}」这首歌喵... T_T")]))
            return

        selection_key = self._selection_key(event)
        cache_key = self._build_cache_key(selection_key)

        response_lines = [f"主人，我为您找到了 {len(songs)} 首歌曲喵！请回复数字告诉我您想听哪一首~"]
        for i, raw_song in enumerate(songs, 1):
            meta = _extract_candidate_meta(_as_dict(raw_song), i - 1)
            title = meta.title or "未知歌曲"
            response_lines.append(
                f"{i}. {title} - {meta.artists_display} 《{meta.album_display}》 [{meta.dur_str}]"
            )

        await event.send(MessageChain([Plain("\n".join(response_lines))]))

        previous = self.waiting_users.get(selection_key)
        if previous and previous.get("key") != cache_key:
            self.song_cache.pop(previous["key"], None)
        self.song_cache[cache_key] = songs
        self.waiting_users[selection_key] = {"key": cache_key, "expire": time.time() + 60}

    # --- LLM play_song Tool + 4D Reranker + Async Media Delivery ---

    @staticmethod
    def _format_llm_play_result(
        status: str,
        title: str,
        *,
        artists: str = "",
        album: str = "",
        dur_str: str = "",
        note: str = "",
    ) -> str:
        """将播放结果转换为带完整元数据与明确失败分类的 LLM 返回值。"""
        if artists or album or dur_str:
            artist_text = artists or "未知歌手"
            album_text = album or "未知专辑"
            dur_text = dur_str or "0:00"
            label = f"《{title}》- {artist_text}（专辑：{album_text}，时长：{dur_text}）"
        else:
            label = f"《{title}》"

        if status == "ok":
            return f"已播放{label}。{note}"
        reason_map = {
            "no_copyright": f"没放成：{label}没有版权（no_copyright），换一首试试。",
            "paid_album": f"没放成：{label}属于付费数字专辑（paid_album），换一首试试。",
            "trial_only": f"没放成：{label}为会员试听曲且解灰失败（trial_only），换一首试试。",
            "unblock_failed": f"没放成：{label}未能获取到可用音源（unblock_failed），换一首试试。",
            "upstream_error": f"没放成：{label}获取音源时上游服务异常（upstream_error），稍后再试。",
            "detail_failed": f"没放成：{label}获取歌曲详情失败（detail_failed）。",
            "expired": f"没放成：{label}搜索缓存已过期（expired），请重试。",
            "bad_index": f"没放成：{label}选歌序号无效（bad_index）。",
        }
        return reason_map.get(status, f"没放成：{label}（{status}），换一首试试。")

    async def _fetch_resolved_song(self, selected_song: dict[str, Any]) -> ResolvedSong:
        """拉取歌曲详情并归一化元数据。"""
        song_id = selected_song.get("id")
        if song_id is None:
            raise ValueError("歌曲缺少有效 ID。")
        song_details = await self.api.get_song_details(song_id)
        if not song_details:
            raise ValueError("无法获取歌曲详细信息。")

        title = str(song_details.get("name") or selected_song.get("name") or "未知歌曲")
        artists = _format_artists(song_details.get("ar"))
        al = _as_dict(song_details.get("al"))
        album = str(al.get("name") or "未知专辑")
        cover_url = str(al.get("picUrl") or "")
        duration_ms = _as_int(song_details.get("dt"), 0)
        dur_str = _format_duration(duration_ms)
        return ResolvedSong(
            song_id=song_id,
            title=title,
            artists=artists,
            album=album,
            dur_str=dur_str,
            cover_url=cover_url,
            duration_ms=duration_ms,
        )

    async def _send_background_fallback_notice(
        self,
        event: AstrMessageEvent,
        title: str,
        *,
        audio_url: str | None = None,
        song_id: Any = None,
    ) -> None:
        """后台异步推歌异常时的温和兜底提示，绝不静默吞错。"""
        fallback_url = str(audio_url or "").strip()
        if not fallback_url and song_id is not None:
            try:
                sid = int(str(song_id).strip())
                if sid > 0:
                    fallback_url = f"https://music.163.com/song?id={sid}"
            except (TypeError, ValueError):
                fallback_url = ""
        text = (
            f"《{title}》发送时出了点状况，可以先点链接听：{fallback_url}"
            if fallback_url
            else f"《{title}》发送失败了，稍后再试一次吧。"
        )
        try:
            await event.send(MessageChain([Plain(text)]))
        except Exception as e:
            logger.warning(f"[play_song] 后台发送兜底提示失败: song={song_id} err={_err_brief(e)}")

    async def _deliver_song_in_background(
        self,
        event: AstrMessageEvent,
        num: int,
        song: ResolvedSong,
        audio_url: str,
        audio_info: dict[str, Any] | None,
    ) -> None:
        """后台异步执行封面下载与音频推送，避免长时间阻塞 LLM 工具调用。"""
        try:
            await self._send_song_messages(
                event,
                num,
                song.title,
                song.artists,
                song.album,
                song.dur_str,
                song.cover_url,
                audio_url,
                audio_info,
            )
        except asyncio.CancelledError:
            logger.info(f"[play_song] 后台推送任务已取消: song={song.song_id}")
            raise
        except Exception as e:
            logger.error(f"[play_song] 后台推送歌曲失败: song={song.song_id} err={_err_brief(e)}")
            await self._send_background_fallback_notice(
                event, song.title, audio_url=audio_url, song_id=song.song_id
            )

    async def _deliver_audio_failure_in_background(
        self, event: AstrMessageEvent, song_id: Any, status: str
    ) -> None:
        """取流失败后的后台提示发送，不阻塞 LLM 工具返回。"""
        try:
            await event.send(MessageChain([Plain(self._audio_fail_text(status))]))
        except asyncio.CancelledError:
            logger.info(f"[play_song] 后台失败提示任务已取消: song={song_id}")
            raise
        except Exception as e:
            logger.warning(f"[play_song] 后台发送取流失败提示异常: song={song_id} err={_err_brief(e)}")

    async def _gather_and_rank_candidates(
        self,
        *,
        song_name: str,
        artist: str,
        version: str,
        strict_match: bool,
        discovery_mode: bool,
    ) -> list[RankedCandidate]:
        """双阶段候选补捞（<= 2 次检索请求）+ 四维确定性重排。"""
        base_limit = max(10, self._get_search_limit())
        primary_terms = list(dict.fromkeys(x for x in (song_name, artist, version) if x))
        primary_q = " ".join(primary_terms)

        pass1 = await self.api.search_songs(primary_q, base_limit)
        pool: list[dict[str, Any]] = []
        seen_ids: set[Any] = set()

        def _append_unique(items: Sequence[dict[str, Any]]) -> None:
            for item in items:
                if not isinstance(item, dict):
                    continue
                sid = item.get("id")
                if sid is None or sid in seen_ids:
                    continue
                seen_ids.add(sid)
                pool.append(item)
                if len(pool) >= MAX_CANDIDATE_POOL_SIZE:
                    break

        _append_unique(pass1 or [])
        ranked = rank_song_candidates(
            pool,
            song_name=song_name,
            artist=artist,
            version=version,
            strict_match=strict_match,
            discovery_mode=discovery_mode,
        )

        has_strong_match = any(
            item.eligible and (not version or item.version_matched) for item in ranked
        )
        if not has_strong_match and (artist or version):
            fallback_q = ""
            fallback_limit = 15
            if version and artist and song_name:
                fallback_q = f"{song_name} {artist}"
                fallback_limit = max(10, base_limit)
            elif version and song_name:
                fallback_q = song_name
            elif artist and song_name and not discovery_mode:
                fallback_q = song_name
            elif discovery_mode and artist and not pool:
                fallback_q = artist

            if fallback_q and fallback_q != primary_q:
                try:
                    pass2 = await self.api.search_songs(fallback_q, fallback_limit)
                    _append_unique(pass2 or [])
                except Exception as e:
                    logger.warning(f"[play_song] Pass-2 补捞失败，保留 Pass-1 候选: {_err_brief(e)}")
                ranked = rank_song_candidates(
                    pool,
                    song_name=song_name,
                    artist=artist,
                    version=version,
                    strict_match=strict_match,
                    discovery_mode=discovery_mode,
                )

        return ranked

    @staticmethod
    def _build_mismatch_feedback(
        *,
        song_name: str,
        artist: str,
        version: str,
        strict_match: bool,
        ranked: Sequence[RankedCandidate],
    ) -> str:
        top5 = _format_candidate_list(ranked, limit=5)
        if artist and not any(c.artist_matched for c in ranked):
            if song_name:
                return (
                    f"未找到由「{artist}」演唱/演奏的《{song_name}》，未自动替播其他版本。"
                    f"相近候选如下（请核对曲名或歌手后重试）：\n{top5}"
                )
            return (
                f"未找到与歌手/演奏者「{artist}」匹配的曲目，未自动播放。"
                f"相近候选如下：\n{top5}"
            )
        if strict_match and version and not any(
            c.title_matched and (not artist or c.artist_matched) and c.version_matched
            for c in ranked
        ):
            return (
                f"严格匹配模式下未找到满足版本「{version}」的曲目，未自动播放。"
                f"相近候选如下（可调整参数或关闭 strict_match 重试）：\n{top5}"
            )
        return (
            f"未找到与《{song_name}》标题匹配的曲目，已拦截跨曲错播。"
            f"相近候选如下（请核对曲名或歌手后重试）：\n{top5}"
        )

    @_llm_tool()
    async def play_song(
        self,
        event: AstrMessageEvent,
        song_name: str = "",
        artist: str = "",
        version: str = "",
        strict_match: bool = False,
        preview_only: bool = False,
        discovery_mode: bool = False,
    ) -> str:
        """当用户希望在聊天中点歌、放歌，或请你分享一首指定歌手/演奏者/版本的歌曲时调用。
        插件会拉取多条候选并按「歌名 + 歌手/演奏者/专辑 + 版本特征 + 热度」四维精准重排，校验真实可播直链后再异步发送。

        Args:
            song_name(string): 可选。纯歌曲或乐曲名称（请勿把歌手名与版本词混进歌名里），例如 "Lemon"、"晴天"、"月光奏鸣曲"。泛点某位歌手或某类风格时可留空并设 discovery_mode=true。
            artist(string): 可选。指定演唱者、演奏者、乐团、厂牌或专辑署名（如 "周杰伦"、"米津玄師"、"郎朗"）。当用户明确指定特定演唱者或演奏版本时，请填写曲库中的真实署名。
            version(string): 可选。期望的版本或编曲特征，如 "piano"、"instrumental"、"live"、"acoustic" 或专辑关键词。
            strict_match(boolean): 可选，默认 false。设为 true 时，若搜索结果中没有任何候选严格匹配指定歌名/歌手/版本，绝不降级放行，仅返回候选清单供换词重试。
            preview_only(boolean): 可选，默认 false。设为 true 时仅返回排序后的前 5 条候选（含歌名、歌手、专辑、时长）而不立即播放。
            discovery_mode(boolean): 可选，默认 false。当用户说「随便来首某人的歌」「来首轻快钢琴曲」这类未指定具体曲名的泛点请求时设为 true，此时 song_name 可留空或填氛围词，插件将豁免标题硬拦截并按歌手/版本/热度选曲。
        """
        cleaned_name = str(song_name or "").strip()
        cleaned_artist = str(artist or "").strip()
        cleaned_version = str(version or "").strip()
        if not (cleaned_name or cleaned_artist or cleaned_version):
            return "点歌失败：歌名不能为空，请提供要播放的歌名、歌手或版本关键词。"

        astr_event = getattr(getattr(event, "context", None), "event", None) or event
        query_label = " ".join(
            x for x in (cleaned_name, cleaned_artist, cleaned_version) if x
        )

        try:
            ranked = await self._gather_and_rank_candidates(
                song_name=cleaned_name,
                artist=cleaned_artist,
                version=cleaned_version,
                strict_match=bool(strict_match),
                discovery_mode=bool(discovery_mode),
            )
        except (TimeoutError, aiohttp.ClientConnectionError, OSError) as e:
            logger.error(f"[play_song] server unreachable: {_err_brief(e)}")
            return "点歌失败（server_unreachable）：连不上音乐服务器（可能没启动）。"
        except Exception as e:
            logger.error(f"[play_song] search failed: {_err_brief(e)}")
            return "点歌失败（upstream_error）：音乐服务器搜索异常。"

        if not ranked:
            return f"没找到「{query_label}」，换个歌名再试。"

        if preview_only:
            return (
                "已检索到以下候选（按匹配度排序，未播放）：\n"
                + _format_candidate_list(ranked, limit=5)
            )

        eligible_candidates = [c for c in ranked if c.eligible]
        if not eligible_candidates:
            return self._build_mismatch_feedback(
                song_name=cleaned_name,
                artist=cleaned_artist,
                version=cleaned_version,
                strict_match=bool(strict_match),
                ranked=ranked,
            )

        top_candidates = eligible_candidates[:TOP_PLAYABLE_FALLBACK_LIMIT]
        first_audio_failure: tuple[ResolvedSong, str] | None = None
        first_detail_failure: tuple[str, str, str, str] | None = None

        for cand in top_candidates:
            fallback_title = cand.meta.title or cleaned_name or query_label
            try:
                resolved = await self._fetch_resolved_song(cand.meta.raw)
            except Exception as e:
                logger.error(f"[play_song] detail failed: {_err_brief(e)}")
                if first_detail_failure is None:
                    first_detail_failure = (
                        fallback_title,
                        cand.meta.artists_display,
                        cand.meta.album_display,
                        cand.meta.dur_str,
                    )
                continue

            try:
                audio = await self.api.get_audio_url(
                    resolved.song_id,
                    self.config.get("quality", "exhigh"),
                    self.config.get("cookie", ""),
                    resolved.duration_ms,
                )
            except Exception as e:
                logger.error(f"[play_song] audio url lookup failed: {_err_brief(e)}")
                if first_audio_failure is None:
                    first_audio_failure = (resolved, "upstream_error")
                continue

            audio_url = str(audio.url or "").strip()
            if audio.status != "ok" or not audio_url:
                fail_status = audio.status if audio.status != "ok" else "unblock_failed"
                logger.info(
                    f"[play_song] song={resolved.song_id} 音源不可用(status={fail_status})，尝试顺延下一候选"
                )
                if first_audio_failure is None:
                    first_audio_failure = (resolved, fail_status)
                continue

            self._spawn_bg_task(
                self._deliver_song_in_background(
                    astr_event, 1, resolved, audio_url, audio.info
                ),
                name=f"netease-play-{resolved.song_id}",
            )
            note = (
                f"（注：该曲目名称与专辑未显式标注「{cleaned_version}」，请按实际歌手与专辑名确认）"
                if (cleaned_version and not cand.version_matched)
                else ""
            )
            return self._format_llm_play_result(
                "ok",
                resolved.title,
                artists=resolved.artists,
                album=resolved.album,
                dur_str=resolved.dur_str,
                note=note,
            )

        if first_audio_failure is not None:
            failed_song, fail_status = first_audio_failure
            self._spawn_bg_task(
                self._deliver_audio_failure_in_background(
                    astr_event, failed_song.song_id, fail_status
                ),
                name=f"netease-fail-{failed_song.song_id}",
            )
            return self._format_llm_play_result(
                fail_status,
                failed_song.title,
                artists=failed_song.artists,
                album=failed_song.album,
                dur_str=failed_song.dur_str,
            )

        err_title, err_artists, err_album, err_dur = first_detail_failure or (
            query_label,
            "",
            "",
            "",
        )
        return self._format_llm_play_result(
            "detail_failed",
            err_title,
            artists=err_artists,
            album=err_album,
            dur_str=err_dur,
        )

    @staticmethod
    def _audio_fail_text(status: str) -> str:
        """按取流状态给失败文案，不再把"会员/没版权/连不上"混成一句。"""
        if status == "no_copyright":
            return "呜喵……这首歌没有版权，放不了喵。"
        if status == "paid_album":
            return "呜喵……这张是付费数字专辑，主人买下来才能听喵。"
        if status == "upstream_error":
            return "呜喵……和音乐服务器的连接断掉了，连不上点歌服务喵。"
        if status == "unblock_failed":
            # 此时往往连试听都拿不到，不能说"只能听试听"
            return "呜喵……这首歌的音源解不开，暂时放不了喵。"
        return "呜喵……这首歌是会员曲，只能听到试听片段，没办法完整放给主人喵。"

    async def play_selected_song(self, event: AstrMessageEvent, cache_key: str, num: int) -> str:
        """Plays the song selected by the user. 返回 "ok" 或失败状态名。"""
        if cache_key not in self.song_cache:
            await event.send(MessageChain([Plain("喵呜~ 主人选择得太久了，搜索结果已经凉掉了哦，请重新点歌吧~")]))
            return "expired"

        songs = self.song_cache[cache_key]
        if not (1 <= num <= len(songs)):
             await event.send(MessageChain([Plain("主人，您输入的数字不对哦，请选择列表里的歌曲编号喵~")]))
             return "bad_index"

        selected_song = _as_dict(songs[num - 1])
        song_id = selected_song.get("id")
        if song_id is None:
            self.song_cache.pop(cache_key, None)
            await event.send(MessageChain([Plain("呜...获取歌曲信息的时候失败了喵...")]))
            return "bad_index"


        try:
            song_details = await self.api.get_song_details(song_id)
            if not song_details:
                raise ValueError("无法获取歌曲详细信息。")

            # 传入配置中的 cookie 与歌曲真实时长（dt），用于识别试听/残片；
            # cookie 由 _probe_audio 放进请求头，不进查询串
            audio = await self.api.get_audio_url(
                song_id,
                self.config["quality"],
                self.config.get("cookie", ""),
                song_details.get("dt", 0),
            )
            if audio.status != "ok" or not audio.url:
                # 试听片段绝不发送：只按状态给文案
                logger.info(f"[play_selected_song] song={song_id} 未放出: status={audio.status}")
                await event.send(MessageChain([Plain(self._audio_fail_text(audio.status))]))
                return audio.status

            title = str(song_details.get("name") or selected_song.get("name") or "未知歌曲")
            artists = _format_artists(song_details.get("ar"))
            al = _as_dict(song_details.get("al"))
            album = str(al.get("name") or "未知专辑")
            cover_url = str(al.get("picUrl") or "")
            dur_str = _format_duration(song_details.get("dt"))

            await self._send_song_messages(event, num, title, artists, album, dur_str, cover_url, audio.url, audio.info)
            return "ok"

        except Exception as e:
            logger.error(f"Netease Music plugin: Failed to play song {song_id}. Error: {_err_brief(e)}")
            await event.send(MessageChain([Plain("呜...获取歌曲信息的时候失败了喵...")]))
            return "detail_failed"
        finally:
            self.song_cache.pop(cache_key, None)

    @staticmethod
    def _quality_display(level: str) -> str:
        """音质代码转「中文名（代码）」，未知档位（含解灰回显）原样返回。"""
        if not level:
            return ""
        try:
            label = NeteaseMusicAPI.quality_label(level)
        except ValueError:
            return level
        return level if label == level else f"{label}（{level}）"

    def _format_quality(self, info: dict[str, Any] | None) -> str:
        """卡片音质：显示实际拿到的 level / 格式 / 码率，字段缺失才退回配置值并标注。"""
        info = info or {}
        # 解灰来源的 level 只是服务端回显，不能当"实际音质"展示，改用 _card_level
        level = info.get("_card_level") or info.get("level") or ""
        fmt = info.get("type") or ""
        br = _as_int(info.get("br"))
        detail = " ".join(x for x in (fmt, f"{br // 1000}k" if br else "") if x)
        if level:
            head = self._quality_display(str(level))
            return f"{head} / {detail}" if detail else head
        cfg = self.config.get("quality", "")
        return f"{cfg} (配置)" if cfg else "未知"

    async def _send_song_messages(self, event: AstrMessageEvent, num: int, title: str, artists: str, album: str, dur_str: str, cover_url: str, audio_url: str, audio_info: dict[str, Any] | None = None):
        """Constructs and sends the song info and audio messages."""
        detail_text = f"""遵命，主人！为您播放第 {num} 首歌曲~

♪ 歌名：{title}
🎤 歌手：{artists}
💿 专辑：{album}
⏳ 时长：{dur_str}
✨ 音质：{self._format_quality(audio_info)}

请主人享用喵~
"""
        info_components = []
        if self.config.get("send_song_info", True):
            info_components.append(Plain(detail_text))

        if self.config.get("send_cover", True):
            image_data = await self.api.download_image(cover_url)
            if image_data:
                info_components.append(Image.fromBase64(base64.b64encode(image_data).decode()))

        if info_components:
            await event.send(MessageChain(info_components))

        # Let OneBot download the audio instead of sending a full WAV as base64.
        try:
            if _is_onebot_event(event):
                await self._send_onebot_audio_url(event, audio_url)
            else:
                await event.send(MessageChain([Record(file=audio_url)]))
        except Exception as e:
            err_msg = str(e)
            if "ffmpeg" in err_msg.lower() or "not found" in err_msg.lower():
                # Fallback if ffmpeg is still unavailable after PATH fix attempt
                logger.warning(f"Netease Music plugin: Record(voice) failed, falling back to link. Error: {err_msg}")
                await event.send(MessageChain([Plain(f"🔊 点击播放：{audio_url}")]))
            else:
                raise

    async def _send_onebot_audio_url(self, event: AstrMessageEvent, audio_url: str):
        """Keep full-song WAV/base64 payloads out of the OneBot WebSocket."""
        message = [{"type": "record", "data": {"file": audio_url}}]
        routing = {}
        if getattr(event, "get_self_id", None) and event.get_self_id():
            routing["self_id"] = str(event.get_self_id())
        if event.is_private_chat():
            await event.bot.send_private_msg(
                user_id=int(event.get_sender_id()), message=message, **routing
            )
        else:
            await event.bot.send_group_msg(
                group_id=int(event.get_group_id()), message=message, **routing
            )

