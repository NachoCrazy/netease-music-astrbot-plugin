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
import urllib.parse
from typing import Dict, Any, Optional, List, Tuple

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


# --- API Wrapper ---
class NeteaseMusicAPI:
    """
    A wrapper for the NeteaseCloudMusicApi to simplify interactions.
    Encapsulates API calls for searching, getting details, and fetching audio URLs.
    """
    def __init__(self, api_url: str, session: aiohttp.ClientSession):
        self.base_url = api_url.rstrip("/")
        self.session = session

    async def search_songs(self, keyword: str, limit: int) -> List[Dict[str, Any]]:
        """Search for songs by keyword."""
        url = f"{self.base_url}/search?keywords={urllib.parse.quote(keyword)}&limit={limit}&type=1"
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            return data.get("result", {}).get("songs", [])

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
        
        self.waiting_users: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.song_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._cache_seq: int = 0
        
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

    @staticmethod
    def _selection_key(event: AstrMessageEvent) -> Tuple[str, str]:
        """Build a per-sender selection key so group members cannot hijack each other."""
        session_id = str(event.get_session_id())
        get_sender = getattr(event, "get_sender_id", None)
        sender_id = get_sender() if callable(get_sender) else None
        return (session_id, "" if sender_id is None else str(sender_id))

    def _build_cache_key(self, selection_key: Tuple[str, str]) -> str:
        """Build a unique, collision-free cache key scoped to (session_id, sender_id)."""
        self._cache_seq += 1
        session_id, sender_id = selection_key
        safe_session = urllib.parse.quote(session_id, safe="")
        safe_sender = urllib.parse.quote(sender_id, safe="")
        return f"{safe_session}:{safe_sender}:{int(time.time())}:{self._cache_seq}"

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
        
        self.waiting_users.clear()
        self.song_cache.clear()

        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
            logger.info("Netease Music plugin: HTTP session closed.")

    def _cleanup_expired_sessions(self, now: Optional[float] = None) -> int:
        """Remove expired per-sender waiting entries and their cached song lists."""
        current = time.time() if now is None else now
        expired_sessions = [
            (selection_key, user_session["key"])
            for selection_key, user_session in list(self.waiting_users.items())
            if user_session["expire"] < current
        ]

        if expired_sessions:
            logger.info(f"Netease Music plugin: Cleaning up {len(expired_sessions)} expired session(s).")
            for selection_key, cache_key in expired_sessions:
                self.waiting_users.pop(selection_key, None)
                self.song_cache.pop(cache_key, None)
        return len(expired_sessions)

    async def _periodic_cleanup(self):
        """A background task that runs periodically to clean up expired sessions."""
        while True:
            await asyncio.sleep(60)  # Run every 60 seconds
            self._cleanup_expired_sessions()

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

        limit = self.config.get("search_limit", 5)
        if not (1 <= num <= limit):
            return

        event.stop_event()

        # Fix: 先清掉 waiting_users，防止平台重试/重复事件导致重复发消息
        self.waiting_users.pop(selection_key, None)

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

        selection_key = self._selection_key(event)
        cache_key = self._build_cache_key(selection_key)

        response_lines = [f"主人，我为您找到了 {len(songs)} 首歌曲喵！请回复数字告诉我您想听哪一首~"]
        for i, song in enumerate(songs, 1):
            artists = " / ".join(a["name"] for a in song.get("artists", []))
            album = song.get("album", {}).get("name", "未知专辑")
            duration_ms = song.get("duration", 0)
            dur_str = f"{duration_ms//60000}:{(duration_ms%60000)//1000:02d}"
            response_lines.append(f"{i}. {song['name']} - {artists} 《{album}》 [{dur_str}]")

        await event.send(MessageChain([Plain("\n".join(response_lines))]))

        previous = self.waiting_users.get(selection_key)
        if previous and previous.get("key") != cache_key:
            self.song_cache.pop(previous["key"], None)
        self.song_cache[cache_key] = songs
        self.waiting_users[selection_key] = {"key": cache_key, "expire": time.time() + 60}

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
