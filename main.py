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
from typing import Any, Awaitable, Dict, List, Optional, Set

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
            artists = " / ".join(a["name"] for a in song.get("artists", []))
            album = song.get("album", {}).get("name", "未知专辑")
            duration_ms = song.get("duration", 0)
            dur_str = f"{duration_ms//60000}:{(duration_ms%60000)//1000:02d}"
            response_lines.append(f"{i}. {song['name']} - {artists} 《{album}》 [{dur_str}]")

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

    @filter.llm_tool()
    async def play_song(self, event: AstrMessageEvent, song_name: str) -> str:
        """当用户希望在聊天中点歌、放一首歌，或希望你主动分享一首歌曲时调用。会自动搜索最匹配的歌曲、校验真实播放直链，先直发歌曲封面信息卡，再后台异步上传语音消息。

        Args:
            song_name(string): 要搜索并播放的歌名，可附带歌手名以提高准确度，例如 "Lemon 米津玄师"。
        """
        cleaned_name = str(song_name or "").strip()
        if not cleaned_name:
            return "点歌失败：歌名不能为空，请提供要播放的歌名。"

        astr_event = self._unwrap_llm_event(event)

        try:
            songs = await self.api.search_songs(cleaned_name, self.config["search_limit"])
        except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as e:
            logger.error(f"Netease Music plugin: [play_song] API search failed: {e!s}")
            return "点歌失败：无法连接到网易云音乐 API 服务，请检查服务是否正常运行。"
        except Exception as e:
            logger.error(f"Netease Music plugin: [play_song] Unexpected search error: {e!s}")
            return "点歌失败：搜索歌曲时发生异常，请稍后重试。"

        if not songs or not isinstance(songs[0], dict) or not songs[0].get("id"):
            return f"未找到与「{cleaned_name}」匹配的歌曲，请换个歌名或加上歌手名再试。"

        first_song = songs[0]
        song_id = first_song["id"]

        try:
            song_details = await self.api.get_song_details(song_id)
        except Exception as e:
            logger.error(
                f"Netease Music plugin: [play_song] Detail fetch failed for song {song_id}: {e!s}"
            )
            return f"点歌失败：获取歌曲「{first_song.get('name') or cleaned_name}」详情失败，请稍后重试。"

        if not isinstance(song_details, dict) or not song_details:
            return f"点歌失败：无法获取歌曲「{first_song.get('name') or cleaned_name}」的详细信息。"

        title = str(song_details.get("name") or first_song.get("name") or cleaned_name)
        artists = (
            " / ".join(
                str(a["name"])
                for a in (song_details.get("ar") or [])
                if isinstance(a, dict) and a.get("name")
            )
            or "未知歌手"
        )
        album_info = song_details.get("al")
        album = (
            str(album_info.get("name"))
            if isinstance(album_info, dict) and album_info.get("name")
            else "未知专辑"
        )
        cover_url = (
            str(album_info.get("picUrl"))
            if isinstance(album_info, dict) and album_info.get("picUrl")
            else ""
        )
        try:
            duration_ms = max(0, int(song_details.get("dt") or 0))
        except (TypeError, ValueError):
            duration_ms = 0
        dur_str = f"{duration_ms // 60000}:{(duration_ms % 60000) // 1000:02d}"

        # Synchronously verify a real playable stream URL before reporting success to the LLM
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
            return f"点歌失败：获取《{title} - {artists}》播放链接时网络异常，请稍后重试。"
        except Exception as e:
            logger.error(
                f"Netease Music plugin: [play_song] Unexpected audio URL error for song {song_id}: {e!s}"
            )
            return f"点歌失败：获取《{title} - {artists}》播放链接失败，请稍后重试。"

        resolved_url = str(audio_url or "").strip()
        if not resolved_url:
            return f"点歌失败：《{title} - {artists}》暂无可用播放链接（可能需要 VIP 会员或暂无版权）。"

        # Send cover + song info card immediately, then offload heavy voice upload to background
        info_components = await self._build_song_card_components(
            title, artists, album, dur_str, cover_url
        )
        try:
            await astr_event.send(MessageChain(info_components))
        except Exception as e:
            logger.error(
                f"Netease Music plugin: [play_song] Info card send failed for song {song_id}: {e!s}"
            )
            return f"点歌失败：发送《{title} - {artists}》歌曲信息卡失败，请稍后重试。"

        self._spawn_bg_task(
            self._deliver_voice_in_background(
                astr_event, song_id, title, artists, resolved_url
            ),
            name=f"netease-voice-{song_id}",
        )
        return f"已发送《{title} - {artists}》的歌曲信息卡，语音正在后台上传发送中。"
