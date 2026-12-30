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
import urllib.parse
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

from astrbot.api import star, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.filter.command import GreedyStr
from astrbot.api.message_components import Plain, Image, Record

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

    async def search_songs(self, keyword: str, limit: int) -> list[dict[str, Any]]:
        """Search for songs by keyword."""
        session = await self._get_session()
        url = f"{self.base_url}/search?keywords={urllib.parse.quote(keyword)}&limit={int(limit)}&type=1"
        async with session.get(url, timeout=DEFAULT_REQUEST_TIMEOUT) as r:
            r.raise_for_status()
            data = _as_dict(await r.json())
            raw_songs = _as_list(_as_dict(data.get("result")).get("songs"))
            return [song for song in raw_songs if isinstance(song, dict)]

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
        self._recent_search_dispatches: dict[tuple[str, str, str], float] = {}
        self._handled_search_event_ids: dict[int, float] = {}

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
        if hasattr(self, "_recent_search_dispatches") and self._recent_search_dispatches is not None:
            self._recent_search_dispatches.clear()
        if hasattr(self, "_handled_search_event_ids") and self._handled_search_event_ids is not None:
            self._handled_search_event_ids.clear()
        self.cleanup_task = None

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

    @staticmethod
    def _extract_event_message_id(event: AstrMessageEvent) -> str:
        """Extract platform message_id from an event when available."""
        msg_obj = getattr(event, "message_obj", None)
        raw_id = getattr(msg_obj, "message_id", None)
        if raw_id is None:
            raw_id = getattr(event, "message_id", None)
        return str(raw_id).strip() if raw_id is not None else ""

    def _claim_search_dispatch(
        self, event: AstrMessageEvent, *, ttl_seconds: float = 10.0
    ) -> bool:
        """Ensure each incoming search message/event is dispatched at most once across handlers."""
        now = time.monotonic()
        if not hasattr(self, "_recent_search_dispatches") or self._recent_search_dispatches is None:
            self._recent_search_dispatches = {}
        if not hasattr(self, "_handled_search_event_ids") or self._handled_search_event_ids is None:
            self._handled_search_event_ids = {}

        cutoff = now - ttl_seconds
        if len(self._recent_search_dispatches) > 64:
            self._recent_search_dispatches = {
                k: ts for k, ts in self._recent_search_dispatches.items() if ts >= cutoff
            }
        if len(self._handled_search_event_ids) > 64:
            self._handled_search_event_ids = {
                k: ts for k, ts in self._handled_search_event_ids.items() if ts >= cutoff
            }

        if getattr(event, "_netease_search_claimed", False):
            return False

        ev_id = id(event)
        prev_ev_ts = self._handled_search_event_ids.get(ev_id)
        if prev_ev_ts is not None and prev_ev_ts >= cutoff:
            return False

        msg_id = self._extract_event_message_id(event)
        msg_key: tuple[str, str, str] | None = None
        if msg_id:
            session_id, sender_id = self._selection_key(event)
            msg_key = (session_id, sender_id, msg_id)
            prev_msg_ts = self._recent_search_dispatches.get(msg_key)
            if prev_msg_ts is not None and prev_msg_ts >= cutoff:
                return False

        if msg_key is not None:
            self._recent_search_dispatches[msg_key] = now
        try:
            setattr(event, "_netease_search_claimed", True)
        except Exception:
            # Fall back to id(event) tracking only when the event rejects dynamic attributes.
            self._handled_search_event_ids[ev_id] = now
        return True

    @filter.command("点歌", alias={"music", "听歌", "网易云"})
    async def cmd_handler(self, event: AstrMessageEvent, keyword: GreedyStr = ""):
        """Handles the '/点歌' command."""
        stop = getattr(event, "stop_event", None)
        if callable(stop):
            stop()
        cleaned = str(keyword or "").strip()
        if not cleaned:
            await event.send(MessageChain([Plain("主人，请告诉我您想听什么歌喵~ 例如：/点歌 Lemon")]))
            return
        if not self._claim_search_dispatch(event):
            return
        await self.search_and_show(event, cleaned)

    @filter.regex(r"(?i)^(来.?一首|播放|听.?听|点歌|唱.?一首|来.?首)\s*([^\s].+?)(的歌|的歌曲|的音乐|歌|曲)?$")
    async def natural_language_handler(self, event: AstrMessageEvent):
        """Handles song requests in natural language."""
        is_stopped = getattr(event, "is_stopped", None)
        if callable(is_stopped) and is_stopped():
            return
        match = re.search(
            r"(?i)^(来.?一首|播放|听.?听|点歌|唱.?一首|来.?首)\s*([^\s].+?)(的歌|的歌曲|的音乐|歌|曲)?$",
            getattr(event, "message_str", "") or "",
        )
        if match:
            keyword = match.group(2).strip()
            if keyword:
                if not self._claim_search_dispatch(event):
                    return
                stop = getattr(event, "stop_event", None)
                if callable(stop):
                    stop()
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
            song = _as_dict(raw_song)
            title = str(song.get("name") or "未知歌曲")
            artists = _format_artists(song.get("artists"))
            album = str(_as_dict(song.get("album")).get("name") or "未知专辑")
            dur_str = _format_duration(song.get("duration"))
            response_lines.append(f"{i}. {title} - {artists} 《{album}》 [{dur_str}]")

        await event.send(MessageChain([Plain("\n".join(response_lines))]))

        previous = self.waiting_users.get(selection_key)
        if previous and previous.get("key") != cache_key:
            self.song_cache.pop(previous["key"], None)
        self.song_cache[cache_key] = songs
        self.waiting_users[selection_key] = {"key": cache_key, "expire": time.time() + 60}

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

