"""
Netease Music Enhanced Plugin for AstrBot
- Author: NachoCrazy
- Repo: https://github.com/NachoCrazy/netease-music-astrbot-plugin
- Features: Interactive song selection, cover display, audio playback, and auto quality fallback.
"""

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
from typing import Any, Awaitable, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

from astrbot.api import star, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.core.message.message_event_result import MessageChain
from astrbot.api.message_components import Plain, Image, Record


# --- Helpers ---
def _find_ffmpeg() -> Optional[str]:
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


# --- Song Search Normalization & Four-Dimensional Deterministic Reranker ---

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

# Minimal trilingual (EN/ZH/JP) script equivalence for the 4 canonical `version` tags.
_VERSION_SCRIPT_GROUPS: Tuple[Tuple[str, ...], ...] = (
    ("piano", "钢琴", "ピアノ"),
    ("instrumental", "inst", "纯音乐", "伴奏", "offvocal"),
    ("live", "现场", "ライブ"),
    ("acoustic", "不插电", "アコースティック"),
)
_VERSION_TAG_TO_GROUP: Dict[str, Tuple[str, ...]] = {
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
    """Normalized metadata extracted from either /cloudsearch or /search song items."""

    raw: Dict[str, Any]
    song_id: Any
    title: str
    title_aliases: Tuple[str, ...]
    artist_names: Tuple[str, ...]
    artist_aliases: Tuple[str, ...]
    album_name: str
    album_aliases: Tuple[str, ...]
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
        ms = max(0, int(self.duration_ms))
        return f"{ms // 60000}:{(ms % 60000) // 1000:02d}"


class RankedCandidate(NamedTuple):
    """Scored song candidate produced by the four-dimensional reranker."""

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
    """Apply Unicode NFKC normalization, lower-casing, and compact CJK variant folding."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    return unicodedata.normalize("NFKC", raw).lower().translate(_CJK_VARIANT_TABLE)


def _compact_text(normed: str) -> str:
    """Remove punctuation, whitespace, and underscores from normalized text."""
    return _COMPACT_STRIP_RE.sub("", normed) if normed else ""


def _strip_parens(normed: str) -> str:
    """Strip bracketed subtitles such as '(Piano Version)' while guarding empty results."""
    stripped = normed
    for _ in range(3):
        nxt = _PAREN_SEGMENT_RE.sub(" ", stripped).strip()
        if nxt == stripped:
            break
        stripped = nxt
    return stripped or normed


def _extract_match_tokens(normed: str) -> List[str]:
    """Emit whole word tokens for Latin/digits and character bigrams for CJK/Kana runs."""
    tokens: List[str] = []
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


def _script_flags(text: str) -> Tuple[bool, bool, bool, bool, bool]:
    """Return (has_han, has_kana, has_latin, has_hangul, has_cyrillic) via Unicode blocks."""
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
    """Pure structural Unicode-script check for cross-script classical/translated titles.

    Allows a pure-Han (Chinese) query to match a foreign-script candidate title
    (Japanese Kana, pure Latin, Hangul, or Cyrillic) when artist is already matched
    and strict_match is False, while blocking same-script or Kana->Latin mismatches.
    """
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


def _clean_str_list(values: Any) -> List[str]:
    if not isinstance(values, list):
        return []
    out: List[str] = []
    for item in values:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def _extract_song_artists(song: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_artists = song.get("ar")
    if not isinstance(raw_artists, list) or not raw_artists:
        raw_artists = song.get("artists")
    if not isinstance(raw_artists, list):
        return []
    return [a for a in raw_artists if isinstance(a, dict)]


def _extract_song_album(song: Dict[str, Any]) -> Dict[str, Any]:
    raw_album = song.get("al")
    if not isinstance(raw_album, dict) or not raw_album:
        raw_album = song.get("album")
    return raw_album if isinstance(raw_album, dict) else {}


def _extract_song_duration_ms(song: Dict[str, Any]) -> int:
    raw_dt = song.get("dt")
    if raw_dt is None:
        raw_dt = song.get("duration")
    try:
        return max(0, int(raw_dt or 0))
    except (TypeError, ValueError):
        return 0


def _extract_candidate_meta(song: Dict[str, Any], raw_rank: int) -> SongCandidateMeta:
    """Extract unified metadata from either /cloudsearch (ar/al/alia/tns/dt) or /search."""
    title = str(song.get("name") or "").strip()
    title_aliases = list(
        dict.fromkeys(
            _clean_str_list(song.get("alia"))
            + _clean_str_list(song.get("alias"))
            + _clean_str_list(song.get("tns"))
            + _clean_str_list(song.get("transNames"))
        )
    )

    artist_names: List[str] = []
    artist_aliases: List[str] = []
    for artist_obj in _extract_song_artists(song):
        name = str(artist_obj.get("name") or "").strip()
        if name:
            artist_names.append(name)
        artist_aliases.extend(_clean_str_list(artist_obj.get("alias")))
        artist_aliases.extend(_clean_str_list(artist_obj.get("alia")))
        artist_aliases.extend(_clean_str_list(artist_obj.get("tns")))
        artist_aliases.extend(_clean_str_list(artist_obj.get("transNames")))

    album_obj = _extract_song_album(song)
    album_name = str(album_obj.get("name") or "").strip()
    album_aliases = list(
        dict.fromkeys(
            _clean_str_list(album_obj.get("alias"))
            + _clean_str_list(album_obj.get("alia"))
            + _clean_str_list(album_obj.get("tns"))
            + _clean_str_list(album_obj.get("transNames"))
        )
    )

    return SongCandidateMeta(
        raw=song,
        song_id=song.get("id"),
        title=title,
        title_aliases=tuple(title_aliases),
        artist_names=tuple(dict.fromkeys(artist_names)),
        artist_aliases=tuple(dict.fromkeys(artist_aliases)),
        album_name=album_name,
        album_aliases=tuple(album_aliases),
        duration_ms=_extract_song_duration_ms(song),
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
) -> Tuple[float, bool]:
    v_norm = _norm_text(variant_text)
    v_full = _compact_text(v_norm)
    if not v_full:
        return -60.0, False
    v_core_norm = _strip_parens(v_norm)
    v_core = _compact_text(v_core_norm)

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


def _compute_title_score(query_title: str, meta: SongCandidateMeta) -> Tuple[float, bool]:
    """Dimension A: normalized title / alias / translation match score (-60 .. +50)."""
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


def _compute_artist_score(query_artist: str, meta: SongCandidateMeta) -> Tuple[float, bool]:
    """Dimension B: artist / performer / alias / album match score (-35 .. +45)."""
    qa_norm = _norm_text(query_artist)
    qa_compact = _compact_text(qa_norm)
    if not qa_compact:
        return 0.0, False

    artist_fields = [_compact_text(_norm_text(x)) for x in (*meta.artist_names, *meta.artist_aliases)]
    artist_fields = [f for f in artist_fields if f]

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
        combined_artist_tokens = set(
            _extract_match_tokens(" ".join(_norm_text(x) for x in (*meta.artist_names, *meta.artist_aliases)))
        )
        if all(tok in combined_artist_tokens for tok in qa_tokens):
            return 35.0, True

    album_fields = [_compact_text(_norm_text(x)) for x in (meta.album_name, *meta.album_aliases)]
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


def _compute_version_score(query_version: str, meta: SongCandidateMeta) -> Tuple[float, bool]:
    """Dimension C: structured version/arrangement matching on title/alia/tns/album (-12 .. +25)."""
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

    raw_parts = [p for p in re.split(r"[\s/+,_-]+", qv_norm) if p]
    part_compacts = [_compact_text(p) for p in raw_parts if _compact_text(p)]
    if len(part_compacts) >= 2:
        hits = sum(1 for p in part_compacts if _match_version_token_in_pool(p, pool_compact))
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
) -> Tuple[float, str]:
    """Legacy mixed-string compatibility when artist is omitted and song_name has multiple tokens.

    Returns (bonus_score, refined_title_query_if_applicable).
    """
    if has_artist:
        return 0.0, ""
    raw_parts = [p for p in re.split(r"\s+", song_name.strip()) if p]
    if len(raw_parts) < 2:
        return 0.0, ""

    title_texts = [meta.title, *meta.title_aliases]
    title_compact_joined = " ".join(_compact_text(_norm_text(t)) for t in title_texts if t)
    artist_album_fields = [
        _compact_text(_norm_text(x))
        for x in (*meta.artist_names, *meta.artist_aliases, meta.album_name, *meta.album_aliases)
        if x
    ]
    meta_pool_compact = " ".join(
        _compact_text(_norm_text(x))
        for x in (meta.title, *meta.title_aliases, meta.album_name, *meta.album_aliases)
        if x
    )

    title_tokens = set(_extract_match_tokens(" ".join(_norm_text(t) for t in title_texts)))
    meta_hits = 0
    unmatched_count = 0
    matched_meta_indices: Set[int] = set()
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
    raw_songs: Sequence[Dict[str, Any]],
    *,
    song_name: str = "",
    artist: str = "",
    version: str = "",
    strict_match: bool = False,
    discovery_mode: bool = False,
) -> List[RankedCandidate]:
    """Deterministically rank song candidates across 4 dimensions: Title, Artist, Version, Rank."""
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

    ranked: List[RankedCandidate] = []
    for meta in metas:
        # Dimension B: Artist / Album
        artist_score, artist_matched = (
            _compute_artist_score(cleaned_artist, meta) if has_artist else (0.0, False)
        )

        # Dimension C: Version / Arrangement
        version_score, version_matched = (
            _compute_version_score(cleaned_version, meta) if has_version else (0.0, False)
        )

        # Legacy mixed-string compatibility when artist is omitted
        mixed_bonus = 0.0
        title_query = cleaned_title
        if not effective_discovery and not has_artist and cleaned_title:
            mixed_bonus, refined_title = _compute_mixed_query_bonus(
                cleaned_title, meta, has_artist=has_artist, has_version=has_version
            )
            if refined_title:
                title_query = refined_title

        # Dimension A: Title match & anti-wrong-song guard
        cross_script_relaxed = False
        if effective_discovery:
            if cleaned_title:
                raw_t_score, _ = _compute_title_score(cleaned_title, meta)
                # Keep discovery mood hint as a gentle tie-breaker (0..+6) so artist/version lead.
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

        # Dimension D: Popularity rank tie-breaker (0..+12 when generic, 0..+5 when constrained)
        rank_score = rank_weight * (1.0 - meta.raw_rank / total)

        total_score = title_score + artist_score + mixed_bonus + version_score + rank_score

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


def _format_candidate_list(candidates: Sequence[RankedCandidate], limit: int = 5) -> str:
    lines: List[str] = []
    for idx, item in enumerate(candidates[:limit], 1):
        meta = item.meta
        lines.append(
            f"{idx}. 《{meta.title}》- {meta.artists_display}（专辑：{meta.album_display}）[{meta.dur_str}]"
        )
    return "\n".join(lines)


# --- API Wrapper ---
class NeteaseMusicAPI:
    """
    A wrapper for the NeteaseCloudMusicApi to simplify interactions.
    Encapsulates API calls for searching, getting details, and fetching audio URLs.
    """
    def __init__(self, api_url: str, session: aiohttp.ClientSession):
        self.base_url = api_url.rstrip("/")
        self.session = session

    async def _fetch_search_endpoint(self, url: str) -> Tuple[bool, List[Dict[str, Any]]]:
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            if not isinstance(data, dict):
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

    async def search_songs(self, keyword: str, limit: int) -> List[Dict[str, Any]]:
        """Search for songs by keyword, preferring /cloudsearch with seamless /search fallback."""
        encoded = urllib.parse.quote(keyword)
        safe_limit = max(1, int(limit))
        cloud_url = f"{self.base_url}/cloudsearch?keywords={encoded}&limit={safe_limit}&type=1"
        legacy_url = f"{self.base_url}/search?keywords={encoded}&limit={safe_limit}&type=1"

        try:
            ok, songs = await self._fetch_search_endpoint(cloud_url)
            if ok:
                return songs
            logger.warning(
                "Netease Music plugin: /cloudsearch returned malformed payload, falling back to /search."
            )
        except Exception as e:
            logger.warning(
                f"Netease Music plugin: /cloudsearch failed, falling back to /search: {e!s}"
            )

        _, fallback_songs = await self._fetch_search_endpoint(legacy_url)
        return fallback_songs

    async def get_song_details(self, song_id: int) -> Optional[Dict[str, Any]]:
        """Get detailed information for a single song."""
        url = f"{self.base_url}/song/detail?ids={str(song_id)}"
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            return data["songs"][0] if data.get("songs") else None

    # 此处增加了 cookie 参数，但默认值为空，不影响原逻辑
    async def get_audio_url(self, song_id: int, quality: str, cookie: str = "") -> Optional[str]:
        """
        Get the audio stream URL for a song with automatic quality fallback.
        """
        qualities_to_try = list(dict.fromkeys([quality, "exhigh", "higher", "standard"]))
        for q in qualities_to_try:
            # 核心修改：在 URL 中拼接 cookie
            url = f"{self.base_url}/song/url/v1?id={str(song_id)}&level={q}&cookie={cookie}"
            async with self.session.get(url) as r:
                r.raise_for_status()
                data = await r.json()
                audio_info = data.get("data", [{}])[0]
                if audio_info.get("url"):
                    return audio_info["url"]
        return None

    async def download_image(self, url: str) -> Optional[bytes]:
        """Download image data from a URL."""
        if not url:
            return None
        async with self.session.get(url) as r:
            if r.status == 200:
                return await r.read()
        return None


# --- Main Plugin Class ---
class Main(star.Star):
    """
    A cat-maid themed Netease Music plugin that allows users to search for,
    select, and play songs directly in the chat.
    """
    def __init__(self, context, config: Optional[Dict[str, Any]] = None):
        super().__init__(context)
        self.config = config or {}
        self.config.setdefault("api_url", "http://127.0.0.1:3000")
        self.config.setdefault("quality", "exhigh")
        self.config.setdefault("search_limit", 5)
        # 仅新增这一行配置初始化
        self.config.setdefault("cookie", "")
        
        self.waiting_users: Dict[str, Dict[str, Any]] = {}
        self.song_cache: Dict[str, List[Dict[str, Any]]] = {}
        
        self.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        self.api = NeteaseMusicAPI(self.config["api_url"], self.http_session)
        
        # Ensure ffmpeg is discoverable for Record components
        self._ffmpeg_path = _find_ffmpeg()
        if self._ffmpeg_path:
            ffmpeg_dir = os.path.dirname(self._ffmpeg_path)
            current_path = os.environ.get("PATH", "")
            if ffmpeg_dir not in current_path:
                os.environ["PATH"] = ffmpeg_dir + os.pathsep + current_path
                logger.info(f"Netease Music plugin: Added ffmpeg directory to PATH: {ffmpeg_dir}")
        else:
            logger.warning("Netease Music plugin: ffmpeg not found in PATH. Record (voice) may fail.")
        
        self.cleanup_task: Optional[asyncio.Task] = None
        self._bg_tasks: Set[asyncio.Task[Any]] = set()

    # --- Lifecycle Hooks ---

    async def initialize(self):
        """Starts the background cleanup task when the plugin is activated."""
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

        pending_bg = [task for task in list(self._bg_tasks) if not task.done()]
        for task in pending_bg:
            task.cancel()
        if pending_bg:
            await asyncio.gather(*pending_bg, return_exceptions=True)
            logger.info(
                f"Netease Music plugin: Cancelled {len(pending_bg)} background voice task(s)."
            )
        self._bg_tasks.clear()

        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
            logger.info("Netease Music plugin: HTTP session closed.")

    async def _periodic_cleanup(self):
        """A background task that runs periodically to clean up expired sessions."""
        while True:
            await asyncio.sleep(60)  # Run every 60 seconds
            now = time.time()
            expired_sessions = []
            
            for session_id, user_session in self.waiting_users.items():
                if user_session['expire'] < now:
                    expired_sessions.append((session_id, user_session['key']))
            
            if expired_sessions:
                logger.info(f"Netease Music plugin: Cleaning up {len(expired_sessions)} expired session(s).")
                for session_id, cache_key in expired_sessions:
                    if session_id in self.waiting_users:
                        del self.waiting_users[session_id]
                    if cache_key in self.song_cache:
                        del self.song_cache[cache_key]

    # --- Event Handlers ---

    @filter.command("点歌", alias={"music", "听歌", "网易云"})
    async def cmd_handler(self, event: AstrMessageEvent, keyword: str = ""):
        """Handles the '/点歌' command."""
        if not keyword.strip():
            await event.send(MessageChain([Plain("主人，请告诉我您想听什么歌喵~ 例如：/点歌 Lemon")]))
            return
        await self.search_and_show(event, keyword.strip())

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
        session_id = event.get_session_id()
        if session_id not in self.waiting_users:
            return

        user_session = self.waiting_users[session_id]
        if time.time() > user_session["expire"]:
            # Let the periodic cleanup handle the removal
            return

        try:
            num = int(event.message_str.strip())
        except ValueError:
            return

        limit = self.config.get("search_limit", 5)
        if not (1 <= num <= limit):
            return

        event.stop_event()

        # Fix: 先清掉 waiting_users，防止平台重试/重复事件导致重复发消息
        del self.waiting_users[session_id]

        await self.play_selected_song(event, user_session["key"], num)

    # --- Core Logic ---

    async def search_and_show(self, event: AstrMessageEvent, keyword: str):
        """Searches for songs and displays the results to the user."""
        try:
            songs = await self.api.search_songs(keyword, self.config["search_limit"])
        except Exception as e:
            logger.error(f"Netease Music plugin: API search failed. Error: {e!s}")
            await event.send(MessageChain([Plain(f"呜喵...和音乐服务器的连接断掉了...主人，请检查一下API服务是否正常运行喵？")]))
            return

        if not songs:
            await event.send(MessageChain([Plain(f"对不起主人...我...我没能找到「{keyword}」这首歌喵... T_T")]))
            return

        cache_key = f"{event.get_session_id()}_{int(time.time())}"
        self.song_cache[cache_key] = songs

        response_lines = [f"主人，我为您找到了 {len(songs)} 首歌曲喵！请回复数字告诉我您想听哪一首~"]
        for i, song in enumerate(songs, 1):
            meta = _extract_candidate_meta(song, i - 1)
            response_lines.append(
                f"{i}. {meta.title} - {meta.artists_display} 《{meta.album_display}》 [{meta.dur_str}]"
            )

        await event.send(MessageChain([Plain("\n".join(response_lines))]))

        self.waiting_users[event.get_session_id()] = {"key": cache_key, "expire": time.time() + 60}

    async def play_selected_song(self, event: AstrMessageEvent, cache_key: str, num: int):
        """Plays the song selected by the user."""
        if cache_key not in self.song_cache:
            await event.send(MessageChain([Plain("喵呜~ 主人选择得太久了，搜索结果已经凉掉了哦，请重新点歌吧~")]))
            return

        songs = self.song_cache[cache_key]
        if not (1 <= num <= len(songs)):
             await event.send(MessageChain([Plain("主人，您输入的数字不对哦，请选择列表里的歌曲编号喵~")]))
             return
             
        selected_song = songs[num - 1]
        song_id = selected_song["id"]
        
        try:
            song_details = await self.api.get_song_details(song_id)
            if not song_details:
                raise ValueError("无法获取歌曲详细信息。")

            # 核心修改：在此处传入配置中的 cookie
            audio_url = await self.api.get_audio_url(song_id, self.config["quality"], self.config.get("cookie", ""))
            if not audio_url:
                await event.send(MessageChain([Plain(f"喵~ 这首歌可能需要VIP或者没有版权，暂时不能为主人播放呢...")]))
                return

            title = song_details.get("name", "")
            artists = " / ".join(a["name"] for a in song_details.get("ar", []))
            album = song_details.get("al", {}).get("name", "未知专辑")
            cover_url = song_details.get("al", {}).get("picUrl", "")
            duration_ms = song_details.get("dt", 0)
            dur_str = f"{duration_ms//60000}:{(duration_ms%60000)//1000:02d}"

            await self._send_song_messages(event, num, title, artists, album, dur_str, cover_url, audio_url)

        except Exception as e:
            logger.error(f"Netease Music plugin: Failed to play song {song_id}. Error: {e!s}")
            await event.send(MessageChain([Plain(f"呜...获取歌曲信息的时候失败了喵...")]))
        finally:
            if cache_key in self.song_cache:
                del self.song_cache[cache_key]

    async def _send_song_messages(self, event: AstrMessageEvent, num: int, title: str, artists: str, album: str, dur_str: str, cover_url: str, audio_url: str):
        """Constructs and sends the song info and audio messages."""
        detail_text = f"""遵命，主人！为您播放第 {num} 首歌曲~

♪ 歌名：{title}
🎤 歌手：{artists}
💿 专辑：{album}
⏳ 时长：{dur_str}
✨ 音质：{self.config['quality']}

请主人享用喵~
"""
        info_components = [Plain(detail_text)]

        image_data = await self.api.download_image(cover_url)
        if image_data:
            info_components.append(Image.fromBase64(base64.b64encode(image_data).decode()))

        await event.send(MessageChain(info_components))
        
        # Try to send as a voice message (Record component)
        try:
            await event.send(MessageChain([Record(file=audio_url)]))
        except Exception as e:
            err_msg = str(e)
            if "ffmpeg" in err_msg.lower() or "not found" in err_msg.lower():
                # Fallback if ffmpeg is still unavailable after PATH fix attempt
                logger.warning(f"Netease Music plugin: Record(voice) failed, falling back to link. Error: {err_msg}")
                await event.send(MessageChain([Plain(f"🔊 点击播放：{audio_url}")]))
            else:
                raise

    # --- LLM Tool & Async Voice Delivery ---

    def _on_bg_task_done(self, task: asyncio.Task[Any]) -> None:
        """Removes finished background tasks and logs unexpected exceptions."""
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                f"Netease Music plugin: Background task {task.get_name()} failed unexpectedly: {exc!s}"
            )

    def _spawn_bg_task(
        self, coro: Awaitable[Any], *, name: Optional[str] = None
    ) -> asyncio.Task[Any]:
        """Tracks a background task with a strong reference until completion or shutdown."""
        task: asyncio.Task[Any] = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_bg_task_done)
        return task

    @staticmethod
    def _unwrap_llm_event(event: Any) -> Any:
        """Extracts the underlying AstrMessageEvent when AstrBot passes a ContextWrapper."""
        return getattr(getattr(event, "context", None), "event", None) or event

    async def _build_song_card_components(
        self,
        title: str,
        artists: str,
        album: str,
        dur_str: str,
        cover_url: str,
    ) -> List[Any]:
        """Builds the song info text and optional cover image components."""
        detail_text = (
            f"♪ 歌名：{title}\n"
            f"🎤 歌手：{artists}\n"
            f"💿 专辑：{album}\n"
            f"⏳ 时长：{dur_str}\n"
            f"✨ 音质：{self.config['quality']}"
        )
        components: List[Any] = [Plain(detail_text)]
        if cover_url:
            try:
                image_data = await self.api.download_image(cover_url)
                if image_data:
                    components.append(
                        Image.fromBase64(base64.b64encode(image_data).decode())
                    )
            except Exception as e:
                logger.warning(
                    f"Netease Music plugin: [play_song] Cover download failed, sending text-only card: {e!s}"
                )
        return components

    async def _send_voice_fallback(
        self,
        event: AstrMessageEvent,
        song_id: Any,
        title: str,
        artists: str,
        audio_url: str,
    ) -> None:
        """Sends a playable link fallback card if background voice delivery fails."""
        song_page_url = f"https://music.163.com/#/song?id={song_id}"
        fallback_text = (
            f"🔊 语音发送失败，可直接点击播放：《{title} - {artists}》\n"
            f"播放链接：{audio_url}\n"
            f"歌曲页面：{song_page_url}"
        )
        try:
            await event.send(MessageChain([Plain(fallback_text)]))
        except Exception as e:
            logger.warning(
                f"Netease Music plugin: [play_song] Fallback link send failed for song {song_id}: {e!s}"
            )

    async def _deliver_voice_in_background(
        self,
        event: AstrMessageEvent,
        song_id: Any,
        title: str,
        artists: str,
        audio_url: str,
    ) -> None:
        """Uploads and sends the audio voice message asynchronously without blocking LLM tool return."""
        try:
            await event.send(MessageChain([Record(file=audio_url)]))
        except asyncio.CancelledError:
            logger.info(
                f"Netease Music plugin: [play_song] Background voice delivery cancelled for song {song_id}."
            )
            raise
        except Exception as e:
            logger.warning(
                f"Netease Music plugin: [play_song] Background voice delivery failed for song {song_id}, falling back to link: {e!s}"
            )
            await self._send_voice_fallback(event, song_id, title, artists, audio_url)

    async def _gather_and_rank_candidates(
        self,
        *,
        song_name: str,
        artist: str,
        version: str,
        strict_match: bool,
        discovery_mode: bool,
    ) -> List[RankedCandidate]:
        """Two-pass candidate gathering (<= 2 API calls) followed by 4D deterministic reranking."""
        base_limit = max(10, int(self.config.get("search_limit", 5) or 5))
        primary_terms = list(dict.fromkeys(x for x in (song_name, artist, version) if x))
        primary_q = " ".join(primary_terms)

        pass1 = await self.api.search_songs(primary_q, base_limit)
        pool: List[Dict[str, Any]] = []
        seen_ids: Set[Any] = set()

        def _append_unique(items: Sequence[Dict[str, Any]]) -> None:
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

        # Conditional Pass 2: if no strong match (eligible + desired version) was found, broaden once.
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
                    logger.warning(
                        f"Netease Music plugin: [play_song] Pass-2 supplemental search failed: {e!s}"
                    )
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

    @filter.llm_tool()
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
        插件会拉取多条候选并按「歌名 + 歌手/演奏者/专辑 + 版本特征 + 热度」四维精准重排，校验真实可播直链后再发送。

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

        astr_event = self._unwrap_llm_event(event)
        query_label = " ".join(x for x in (cleaned_name, cleaned_artist, cleaned_version) if x)

        try:
            ranked = await self._gather_and_rank_candidates(
                song_name=cleaned_name,
                artist=cleaned_artist,
                version=cleaned_version,
                strict_match=bool(strict_match),
                discovery_mode=bool(discovery_mode),
            )
        except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as e:
            logger.error(f"Netease Music plugin: [play_song] API search failed: {e!s}")
            return "点歌失败：无法连接到网易云音乐 API 服务，请检查服务是否正常运行。"
        except Exception as e:
            logger.error(f"Netease Music plugin: [play_song] Unexpected search error: {e!s}")
            return "点歌失败：搜索歌曲时发生异常，请稍后重试。"

        if not ranked:
            return f"未找到与「{query_label}」匹配的歌曲，请换个歌名或加上歌手名再试。"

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

        # Top-3 high-scoring eligible candidates: automatically fall through unplayable VIP/copyright tracks
        last_failure_msg: Optional[str] = None
        for cand in eligible_candidates[:TOP_PLAYABLE_FALLBACK_LIMIT]:
            song_id = cand.meta.song_id
            fallback_title = cand.meta.title or cleaned_name or query_label

            try:
                song_details = await self.api.get_song_details(song_id)
            except Exception as e:
                logger.error(
                    f"Netease Music plugin: [play_song] Detail fetch failed for song {song_id}: {e!s}"
                )
                if last_failure_msg is None:
                    last_failure_msg = (
                        f"点歌失败：获取歌曲「{fallback_title}」详情失败，请稍后重试。"
                    )
                continue

            if not isinstance(song_details, dict) or not song_details:
                if last_failure_msg is None:
                    last_failure_msg = (
                        f"点歌失败：无法获取歌曲「{fallback_title}」的详细信息。"
                    )
                continue

            title = str(song_details.get("name") or cand.meta.title or fallback_title)
            artists = (
                " / ".join(
                    str(a["name"])
                    for a in (song_details.get("ar") or [])
                    if isinstance(a, dict) and a.get("name")
                )
                or cand.meta.artists_display
            )
            album_info = song_details.get("al")
            album = (
                str(album_info.get("name"))
                if isinstance(album_info, dict) and album_info.get("name")
                else cand.meta.album_display
            )
            cover_url = (
                str(album_info.get("picUrl"))
                if isinstance(album_info, dict) and album_info.get("picUrl")
                else ""
            )
            try:
                duration_ms = max(0, int(song_details.get("dt") or cand.meta.duration_ms or 0))
            except (TypeError, ValueError):
                duration_ms = cand.meta.duration_ms
            dur_str = f"{duration_ms // 60000}:{(duration_ms % 60000) // 1000:02d}"

            try:
                audio_url = await self.api.get_audio_url(
                    song_id,
                    self.config["quality"],
                    self.config.get("cookie", ""),
                )
            except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as e:
                logger.error(
                    f"Netease Music plugin: [play_song] Audio URL fetch failed for song {song_id}: {e!s}"
                )
                if last_failure_msg is None:
                    last_failure_msg = (
                        f"点歌失败：获取《{title}》- {artists}（专辑：{album}，时长：{dur_str}）"
                        "播放链接时网络异常，请稍后重试。"
                    )
                continue
            except Exception as e:
                logger.error(
                    f"Netease Music plugin: [play_song] Unexpected audio URL error for song {song_id}: {e!s}"
                )
                if last_failure_msg is None:
                    last_failure_msg = (
                        f"点歌失败：获取《{title}》- {artists}（专辑：{album}，时长：{dur_str}）"
                        "播放链接失败，请稍后重试。"
                    )
                continue

            resolved_url = str(audio_url or "").strip()
            if not resolved_url:
                logger.info(
                    f"Netease Music plugin: [play_song] Candidate {song_id} ({title}) has no playable stream, trying next."
                )
                if last_failure_msg is None:
                    last_failure_msg = (
                        f"点歌失败：《{title}》- {artists}（专辑：{album}，时长：{dur_str}）"
                        "暂无可用播放链接（可能需要 VIP 会员或暂无版权）。"
                    )
                continue

            # Synchronously send cover + info card, then offload voice upload to background
            info_components = await self._build_song_card_components(
                title, artists, album, dur_str, cover_url
            )
            try:
                await astr_event.send(MessageChain(info_components))
            except Exception as e:
                logger.error(
                    f"Netease Music plugin: [play_song] Info card send failed for song {song_id}: {e!s}"
                )
                return f"点歌失败：发送《{title}》- {artists}歌曲信息卡失败，请稍后重试。"

            self._spawn_bg_task(
                self._deliver_voice_in_background(
                    astr_event, song_id, title, artists, resolved_url
                ),
                name=f"netease-voice-{song_id}",
            )
            note = ""
            if cleaned_version and not cand.version_matched:
                note = (
                    f"（注：该曲目名称与专辑未显式标注「{cleaned_version}」，"
                    "请按实际歌手与专辑名确认）"
                )
            return (
                f"已播放《{title}》- {artists}（专辑：{album}，时长：{dur_str}），"
                f"歌曲信息卡已发送，语音正在后台上传发送中。{note}"
            )

        return last_failure_msg or f"点歌失败：《{query_label}》暂无可播放音源。"
