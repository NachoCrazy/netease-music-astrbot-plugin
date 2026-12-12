"""Unit tests for per-sender group song-selection isolation."""

from __future__ import annotations

import asyncio
import atexit
import importlib.util
import os
import shutil
import sys
import tempfile
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

if not os.environ.get("ASTRBOT_ROOT"):
    _tmp_astrbot_root = tempfile.mkdtemp(prefix="astrbot_music_upstream_test_")
    os.environ["ASTRBOT_ROOT"] = _tmp_astrbot_root
    atexit.register(shutil.rmtree, _tmp_astrbot_root, True)


def _ensure_astrbot_available() -> None:
    """Provide minimal AstrBot stubs only when running outside an AstrBot environment."""
    try:
        import astrbot.api  # noqa: F401
        return
    except ImportError:
        pass

    class _Star:
        def __init__(self, context: Any) -> None:
            self.context = context

    class _Logger:
        def info(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def warning(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def error(self, *_args: Any, **_kwargs: Any) -> None:
            pass

    class _Filter:
        @staticmethod
        def command(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

        @staticmethod
        def regex(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

    class _MessageChain:
        def __init__(self, chain: list[Any] | None = None) -> None:
            self.chain = list(chain or [])

    class _Plain:
        def __init__(self, text: str) -> None:
            self.text = text

    class _Image:
        @classmethod
        def fromBase64(cls, data: str) -> SimpleNamespace:  # noqa: N802
            return SimpleNamespace(base64=data)

    class _Record:
        def __init__(self, file: str) -> None:
            self.file = file

    astrbot_pkg = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    api_mod.star = SimpleNamespace(Star=_Star)
    api_mod.logger = _Logger()

    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.AstrMessageEvent = object
    event_mod.filter = _Filter

    msg_comp_mod = types.ModuleType("astrbot.api.message_components")
    msg_comp_mod.Plain = _Plain
    msg_comp_mod.Image = _Image
    msg_comp_mod.Record = _Record

    core_mod = types.ModuleType("astrbot.core")
    core_msg_mod = types.ModuleType("astrbot.core.message")
    mer_mod = types.ModuleType("astrbot.core.message.message_event_result")
    mer_mod.MessageChain = _MessageChain

    for name, mod in [
        ("astrbot", astrbot_pkg),
        ("astrbot.api", api_mod),
        ("astrbot.api.event", event_mod),
        ("astrbot.api.message_components", msg_comp_mod),
        ("astrbot.core", core_mod),
        ("astrbot.core.message", core_msg_mod),
        ("astrbot.core.message.message_event_result", mer_mod),
    ]:
        sys.modules.setdefault(name, mod)


_ensure_astrbot_available()

from astrbot.api.message_components import Plain, Record  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
MAIN_PATH = REPO_ROOT / "main.py"


def _load_plugin_module():
    spec = importlib.util.spec_from_file_location("netease_music_upstream_main", MAIN_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plugin_mod = _load_plugin_module()
Main = plugin_mod.Main


class FakeEvent:
    """Minimal AstrMessageEvent double for group/sender isolation tests."""

    def __init__(
        self,
        *,
        session_id: str = "group_10001",
        sender_id: Any = "user_a",
        message_str: str = "",
    ) -> None:
        self._session_id = session_id
        self._sender_id = sender_id
        self.message_str = message_str
        self.stopped = False
        self.sent: list[Any] = []

    def get_session_id(self) -> str:
        return self._session_id

    def get_sender_id(self) -> Any:
        return self._sender_id

    def stop_event(self) -> None:
        self.stopped = True

    async def send(self, message: Any) -> None:
        self.sent.append(message)


class FakeAPI:
    """Deterministic in-memory Netease API stub."""

    def __init__(self, search_map: dict[str, list[dict[str, Any]]]) -> None:
        self.search_map = search_map
        self.played_song_ids: list[int] = []

    async def search_songs(self, keyword: str, limit: int) -> list[dict[str, Any]]:
        return list(self.search_map.get(keyword, []))[:limit]

    async def get_song_details(self, song_id: int) -> dict[str, Any]:
        return {
            "id": song_id,
            "name": f"Song-{song_id}",
            "ar": [{"name": f"Artist-{song_id}"}],
            "al": {"name": f"Album-{song_id}", "picUrl": ""},
            "dt": 210_000,
        }

    async def get_audio_url(self, song_id: int, quality: str, cookie: str = "",
                            duration_ms: int = 0):
        # 合并 PR #15 后取流返回 AudioResult（带状态），不再是裸 URL 字符串
        self.played_song_ids.append(song_id)
        return plugin_mod.AudioResult(
            url=f"https://example.invalid/audio/{song_id}.mp3", status="ok", info={}
        )

    async def download_image(self, url: str) -> bytes | None:
        return None


def _song(song_id: int, name: str) -> dict[str, Any]:
    return {
        "id": song_id,
        "name": name,
        "artists": [{"name": "歌手"}],
        "album": {"name": "专辑"},
        "duration": 210_000,
    }


def _plain_texts(sent: list[Any]) -> str:
    return "\n".join(
        comp.text
        for chain in sent
        for comp in getattr(chain, "chain", [])
        if isinstance(comp, Plain)
    )


def _new_plugin(api: FakeAPI) -> Main:
    plugin = Main(context=SimpleNamespace(), config={"search_limit": 5})
    plugin.api = api
    return plugin


def test_other_member_number_does_not_hijack_selection() -> None:
    """Another group member sending a digit must not hijack or consume User B's menu."""

    async def _run() -> None:
        api = FakeAPI({"jay": [_song(101, "晴天"), _song(102, "夜曲")]})
        plugin = _new_plugin(api)
        try:
            await plugin.search_and_show(
                FakeEvent(session_id="group_1", sender_id="user_b"), "jay"
            )
            assert ("group_1", "user_b") in plugin.waiting_users
            b_cache_key = plugin.waiting_users[("group_1", "user_b")]["key"]

            hijack = FakeEvent(session_id="group_1", sender_id="user_a", message_str="2")
            await plugin.number_selection_handler(hijack)
            assert hijack.stopped is False
            assert hijack.sent == []
            assert ("group_1", "user_b") in plugin.waiting_users
            assert b_cache_key in plugin.song_cache
            assert api.played_song_ids == []

            pick = FakeEvent(session_id="group_1", sender_id="user_b", message_str="2")
            await plugin.number_selection_handler(pick)
            assert pick.stopped is True
            assert ("group_1", "user_b") not in plugin.waiting_users
            assert b_cache_key not in plugin.song_cache
            assert api.played_song_ids == [102]
            assert "Song-102" in _plain_texts(pick.sent)
            assert any(
                isinstance(comp, Record) and comp.file == "https://example.invalid/audio/102.mp3"
                for chain in pick.sent
                for comp in chain.chain
            )
        finally:
            await plugin.terminate()

    asyncio.run(_run())


def test_concurrent_group_members_and_re_search_isolation() -> None:
    """Concurrent searches in the same group stay isolated, including re-searches."""

    async def _run() -> None:
        api = FakeAPI(
            {
                "u1_old": [_song(201, "旧歌")],
                "u1_new": [_song(202, "新歌")],
                "u10": [_song(301, "十号一"), _song(302, "十号二")],
                "u1_2": [_song(401, "下划线曲")],
            }
        )
        plugin = _new_plugin(api)
        try:
            await plugin.search_and_show(FakeEvent(session_id="g1", sender_id="u1"), "u1_old")
            old_u1_key = plugin.waiting_users[("g1", "u1")]["key"]

            await plugin.search_and_show(FakeEvent(session_id="g1", sender_id="u10"), "u10")
            u10_key = plugin.waiting_users[("g1", "u10")]["key"]

            await plugin.search_and_show(FakeEvent(session_id="g1", sender_id="u1_2"), "u1_2")
            u1_2_key = plugin.waiting_users[("g1", "u1_2")]["key"]

            # u1 searches again -> evicts only u1's previous cache, leaving u10 and u1_2 intact
            await plugin.search_and_show(FakeEvent(session_id="g1", sender_id="u1"), "u1_new")
            new_u1_key = plugin.waiting_users[("g1", "u1")]["key"]
            assert old_u1_key not in plugin.song_cache
            assert new_u1_key in plugin.song_cache
            assert u10_key in plugin.song_cache
            assert u1_2_key in plugin.song_cache

            pick_u10 = FakeEvent(session_id="g1", sender_id="u10", message_str="2")
            pick_u1_2 = FakeEvent(session_id="g1", sender_id="u1_2", message_str="1")
            pick_u1 = FakeEvent(session_id="g1", sender_id="u1", message_str="1")
            await plugin.number_selection_handler(pick_u10)
            await plugin.number_selection_handler(pick_u1_2)
            await plugin.number_selection_handler(pick_u1)

            assert pick_u10.stopped and pick_u1_2.stopped and pick_u1.stopped
            assert api.played_song_ids == [302, 401, 202]
            assert plugin.waiting_users == {}
            assert plugin.song_cache == {}
        finally:
            await plugin.terminate()

    asyncio.run(_run())


def test_delimiter_edge_keys_and_missing_sender_fallback() -> None:
    """Escaped cache keys and tuple selection keys prevent delimiter collisions."""

    async def _run() -> None:
        api = FakeAPI({"a": [_song(501, "曲A")], "b": [_song(502, "曲B")]})
        plugin = _new_plugin(api)
        try:
            ev1 = FakeEvent(session_id="group:1", sender_id="u:2")
            ev2 = FakeEvent(session_id="group", sender_id="1:u:2")
            await plugin.search_and_show(ev1, "a")
            await plugin.search_and_show(ev2, "b")

            k1 = plugin.waiting_users[("group:1", "u:2")]["key"]
            k2 = plugin.waiting_users[("group", "1:u:2")]["key"]
            assert k1 != k2
            assert len(plugin.song_cache) == 2

            # Event without get_sender_id gracefully degrades to empty sender_id
            minimal_ev = SimpleNamespace(get_session_id=lambda: "dm_1")
            assert plugin._selection_key(minimal_ev) == ("dm_1", "")
        finally:
            await plugin.terminate()

    asyncio.run(_run())


def test_expiry_and_periodic_cleanup_isolated_per_sender() -> None:
    """Expiring one sender cleans only their state and never blocks or removes another."""

    async def _run() -> None:
        api = FakeAPI({"a": [_song(601, "活跃")], "b": [_song(602, "过期1")], "c": [_song(603, "过期2")]})
        plugin = _new_plugin(api)
        try:
            await plugin.search_and_show(FakeEvent(session_id="g1", sender_id="a"), "a")
            await plugin.search_and_show(FakeEvent(session_id="g1", sender_id="b"), "b")
            await plugin.search_and_show(FakeEvent(session_id="g1", sender_id="c"), "c")

            key_a = plugin.waiting_users[("g1", "a")]["key"]
            key_b = plugin.waiting_users[("g1", "b")]["key"]
            key_c = plugin.waiting_users[("g1", "c")]["key"]

            past = time.time() - 5
            plugin.waiting_users[("g1", "b")]["expire"] = past
            plugin.waiting_users[("g1", "c")]["expire"] = past

            # Lazy expiry on number selection cleans only user b without stopping event
            expired_pick = FakeEvent(session_id="g1", sender_id="b", message_str="1")
            await plugin.number_selection_handler(expired_pick)
            assert expired_pick.stopped is False
            assert ("g1", "b") not in plugin.waiting_users
            assert key_b not in plugin.song_cache
            assert ("g1", "a") in plugin.waiting_users
            assert key_a in plugin.song_cache

            # Periodic sweep cleans remaining expired user c only
            cleaned = plugin._cleanup_expired_sessions()
            assert cleaned == 1
            assert ("g1", "c") not in plugin.waiting_users
            assert key_c not in plugin.song_cache
            assert ("g1", "a") in plugin.waiting_users
            assert key_a in plugin.song_cache

            # Active user a can still complete selection
            active_pick = FakeEvent(session_id="g1", sender_id="a", message_str="1")
            await plugin.number_selection_handler(active_pick)
            assert active_pick.stopped is True
            assert api.played_song_ids == [601]
        finally:
            await plugin.terminate()

    asyncio.run(_run())


def test_terminate_cancels_cleanup_and_clears_state() -> None:
    """Plugin shutdown cancels the periodic task, clears caches, and closes aiohttp."""

    async def _run() -> None:
        api = FakeAPI({"s": [_song(701, "关服曲")]})
        plugin = _new_plugin(api)
        await plugin.initialize()
        assert plugin.cleanup_task is not None and not plugin.cleanup_task.done()

        await plugin.search_and_show(FakeEvent(session_id="g1", sender_id="u1"), "s")
        assert len(plugin.waiting_users) == 1
        assert len(plugin.song_cache) == 1

        # terminate() 现在会把 cleanup_task / http_session 置空（惰性会话），
        # 所以先持有引用再断言它们已被取消/关闭。
        task = plugin.cleanup_task
        session = plugin.http_session

        await plugin.terminate()
        assert task.cancelled()
        assert plugin.waiting_users == {}
        assert plugin.song_cache == {}
        assert plugin.cleanup_task is None
        assert plugin.http_session is None
        assert session.closed is True

    asyncio.run(_run())


@pytest.mark.parametrize("raw_sender", [0, 12345, "12345"])
def test_numeric_and_string_sender_ids_normalize_cleanly(raw_sender: Any) -> None:
    """Numeric sender IDs (including 0) normalize to non-empty string keys."""
    ev = FakeEvent(session_id="g1", sender_id=raw_sender)
    assert Main._selection_key(ev) == ("g1", str(raw_sender))
