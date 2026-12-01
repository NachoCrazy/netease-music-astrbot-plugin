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
from typing import Any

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


def _err_brief(exc: BaseException) -> str:
    """Summarize an exception without echoing sensitive URLs or headers."""
    status = getattr(exc, "status", None)
    return f"{type(exc).__name__}({status})" if status else type(exc).__name__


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

    # 此处增加了 cookie 参数，但默认值为空，不影响原逻辑
    async def get_audio_url(self, song_id: int, quality: str, cookie: str = "") -> str | None:
        """
        Get the audio stream URL for a song with automatic quality fallback.
        Sends optional Cookie strictly via HTTP headers rather than GET query params.
        """
        session = await self._get_session()
        clean_quality = str(quality or "").strip() or "exhigh"
        qualities_to_try = list(dict.fromkeys([clean_quality, "exhigh", "higher", "standard"]))
        headers = _cookie_headers(cookie)
        sid = urllib.parse.quote(str(song_id), safe="")
        for q in qualities_to_try:
            q_enc = urllib.parse.quote(q, safe="")
            url = f"{self.base_url}/song/url/v1?id={sid}&level={q_enc}"
            async with session.get(url, headers=headers, timeout=DEFAULT_REQUEST_TIMEOUT) as r:
                r.raise_for_status()
                data = _as_dict(await r.json())
                audio_info = _first_dict(data.get("data"))
                if audio_info.get("url"):
                    return str(audio_info["url"])
        return None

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

        self.waiting_users: dict[str, dict[str, Any]] = {}
        self.song_cache: dict[str, list[dict[str, Any]]] = {}

        # Lazily create ClientSession on async paths to avoid sync-init loop warnings.
        self.http_session: aiohttp.ClientSession | None = None
        self.api = NeteaseMusicAPI(self.config["api_url"], session_getter=self._ensure_session)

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

        self.cleanup_task: asyncio.Task | None = None

    def _get_search_limit(self) -> int:
        return max(1, min(50, _as_int(self.config.get("search_limit", 5), 5)))

    async def _ensure_session(self) -> aiohttp.ClientSession:
        """Create and reuse an aiohttp.ClientSession safely inside an event loop."""
        if self.http_session is None or self.http_session.closed:
            self.http_session = aiohttp.ClientSession(timeout=DEFAULT_REQUEST_TIMEOUT)
        return self.http_session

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
        self.cleanup_task = None

        if self.http_session is not None:
            session = self.http_session
            self.http_session = None
            if not session.closed:
                await session.close()
                logger.info("Netease Music plugin: HTTP session closed.")

    async def _periodic_cleanup(self):
        """A background task that runs periodically to clean up expired sessions."""
        while True:
            await asyncio.sleep(60)  # Run every 60 seconds
            now = time.time()
            expired_sessions = []

            for session_id, user_session in list(self.waiting_users.items()):
                if user_session.get("expire", 0) < now:
                    expired_sessions.append((session_id, user_session.get("key")))

            if expired_sessions:
                logger.info(f"Netease Music plugin: Cleaning up {len(expired_sessions)} expired session(s).")
                for session_id, cache_key in expired_sessions:
                    self.waiting_users.pop(session_id, None)
                    if cache_key:
                        self.song_cache.pop(cache_key, None)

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

        cache_key = str(user_session.get("key") or "")
        cached_songs = self.song_cache.get(cache_key)
        max_choice = len(cached_songs) if isinstance(cached_songs, list) else self._get_search_limit()
        if not (1 <= num <= max_choice):
            return

        event.stop_event()

        # Fix: 先清掉 waiting_users，防止平台重试/重复事件导致重复发消息
        self.waiting_users.pop(session_id, None)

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

        cache_key = f"{event.get_session_id()}_{int(time.time())}"
        self.song_cache[cache_key] = songs

        response_lines = [f"主人，我为您找到了 {len(songs)} 首歌曲喵！请回复数字告诉我您想听哪一首~"]
        for i, raw_song in enumerate(songs, 1):
            song = _as_dict(raw_song)
            title = str(song.get("name") or "未知歌曲")
            artists = _format_artists(song.get("artists"))
            album = str(_as_dict(song.get("album")).get("name") or "未知专辑")
            dur_str = _format_duration(song.get("duration"))
            response_lines.append(f"{i}. {title} - {artists} 《{album}》 [{dur_str}]")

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

        selected_song = _as_dict(songs[num - 1])
        song_id = selected_song.get("id")
        if song_id is None:
            self.song_cache.pop(cache_key, None)
            await event.send(MessageChain([Plain("呜...获取歌曲信息的时候失败了喵...")]))
            return

        try:
            song_details = await self.api.get_song_details(song_id)
            if not song_details:
                raise ValueError("无法获取歌曲详细信息。")

            # 通过 HTTP Cookie 请求头传递可选 cookie，避免拼入 URL 查询参数
            audio_url = await self.api.get_audio_url(song_id, self.config["quality"], self.config.get("cookie", ""))
            if not audio_url:
                await event.send(MessageChain([Plain("喵~ 这首歌可能需要VIP或者没有版权，暂时不能为主人播放呢...")]))
                return

            title = str(song_details.get("name") or selected_song.get("name") or "未知歌曲")
            artists = _format_artists(song_details.get("ar"))
            al = _as_dict(song_details.get("al"))
            album = str(al.get("name") or "未知专辑")
            cover_url = str(al.get("picUrl") or "")
            dur_str = _format_duration(song_details.get("dt"))

            await self._send_song_messages(event, num, title, artists, album, dur_str, cover_url, audio_url)

        except Exception as e:
            logger.error(f"Netease Music plugin: Failed to play song {song_id}. Error: {_err_brief(e)}")
            await event.send(MessageChain([Plain("呜...获取歌曲信息的时候失败了喵...")]))
        finally:
            self.song_cache.pop(cache_key, None)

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
