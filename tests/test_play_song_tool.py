"""Focused unit tests for the play_song LLM tool and async voice delivery."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest

PLUGIN_PATH = Path(__file__).resolve().parents[1] / "main.py"


def _load_plugin_module():
    """Load main.py with lightweight astrbot stubs if AstrBot is not installed."""
    injected: dict[str, Any] = {}
    if "astrbot" not in sys.modules:
        astrbot_mod = types.ModuleType("astrbot")
        api_mod = types.ModuleType("astrbot.api")
        event_mod = types.ModuleType("astrbot.api.event")
        comp_mod = types.ModuleType("astrbot.api.message_components")
        core_mod = types.ModuleType("astrbot.core")
        msg_mod = types.ModuleType("astrbot.core.message")
        mer_mod = types.ModuleType("astrbot.core.message.message_event_result")

        class _Star:
            def __init__(self, context: Any = None):
                self.context = context

        class _Logger:
            def info(self, *args: Any, **kwargs: Any) -> None:
                pass

            def warning(self, *args: Any, **kwargs: Any) -> None:
                pass

            def error(self, *args: Any, **kwargs: Any) -> None:
                pass

        class _Filter:
            @staticmethod
            def command(*args: Any, **kwargs: Any):
                return lambda fn: fn

            @staticmethod
            def regex(*args: Any, **kwargs: Any):
                return lambda fn: fn

            @staticmethod
            def llm_tool(*args: Any, **kwargs: Any):
                def _decorator(fn: Any) -> Any:
                    fn._is_llm_tool = True
                    return fn

                return _decorator

        class _Plain:
            def __init__(self, text: str):
                self.text = text

        class _Image:
            def __init__(self, data: str):
                self.data = data

            @classmethod
            def fromBase64(cls, data: str) -> "_Image":
                return cls(data)

        class _Record:
            def __init__(self, file: str):
                self.file = file

        class _MessageChain:
            def __init__(self, chain: list[Any]):
                self.chain = list(chain)

        api_mod.star = types.SimpleNamespace(Star=_Star)
        api_mod.logger = _Logger()
        event_mod.AstrMessageEvent = object
        event_mod.filter = _Filter
        comp_mod.Plain = _Plain
        comp_mod.Image = _Image
        comp_mod.Record = _Record
        mer_mod.MessageChain = _MessageChain

        injected = {
            "astrbot": astrbot_mod,
            "astrbot.api": api_mod,
            "astrbot.api.event": event_mod,
            "astrbot.api.message_components": comp_mod,
            "astrbot.core": core_mod,
            "astrbot.core.message": msg_mod,
            "astrbot.core.message.message_event_result": mer_mod,
        }
        sys.modules.update(injected)

    spec = importlib.util.spec_from_file_location("netease_music_playsong_test", PLUGIN_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PLUGIN_MOD = _load_plugin_module()


class FakeEvent:
    """Minimal event double recording sent MessageChains."""

    def __init__(self, *, voice_hook: Any = None):
        self.sent: list[Any] = []
        self._voice_hook = voice_hook

    async def send(self, chain: Any) -> None:
        components = getattr(chain, "chain", chain)
        if components and isinstance(components[0], PLUGIN_MOD.Record) and self._voice_hook:
            await self._voice_hook(components[0])
        self.sent.append(chain)


def _components(chain: Any) -> list[Any]:
    return list(getattr(chain, "chain", chain))


def _make_plugin() -> Any:
    plugin = PLUGIN_MOD.Main(context=None, config={"api_url": "http://127.0.0.1:3000"})
    plugin.api.search_songs = AsyncMock(
        return_value=[{"id": 12345, "name": "Lemon"}]
    )
    plugin.api.get_song_details = AsyncMock(
        return_value={
            "id": 12345,
            "name": "Lemon",
            "ar": [{"name": "米津玄師"}],
            "al": {"name": "Lemon", "picUrl": "https://img.example/lemon.jpg"},
            "dt": 255000,
        }
    )
    plugin.api.get_audio_url = AsyncMock(
        return_value="https://audio.example/lemon.mp3"
    )
    plugin.api.download_image = AsyncMock(return_value=b"\x89PNG\r\n\x1a\nfake")
    return plugin


@pytest.mark.asyncio
async def test_play_song_sends_card_immediately_and_offloads_voice_in_background():
    voice_started = asyncio.Event()
    allow_voice_finish = asyncio.Event()

    async def _slow_voice(_record: Any) -> None:
        voice_started.set()
        await allow_voice_finish.wait()

    plugin = _make_plugin()
    real_event = FakeEvent(voice_hook=_slow_voice)
    # Simulate AstrBot ContextWrapper[AstrAgentContext]
    wrapped_event = types.SimpleNamespace(context=types.SimpleNamespace(event=real_event))

    try:
        result = await plugin.play_song(wrapped_event, "Lemon 米津玄師")
        assert "Lemon" in result
        assert "米津玄師" in result
        # Info card + cover image were sent synchronously before play_song returned
        assert len(real_event.sent) == 1
        card_parts = _components(real_event.sent[0])
        assert isinstance(card_parts[0], PLUGIN_MOD.Plain)
        assert "Lemon" in card_parts[0].text
        assert "4:15" in card_parts[0].text
        assert len(card_parts) == 2
        assert isinstance(card_parts[1], PLUGIN_MOD.Image)
        # Voice upload runs asynchronously in a strongly-referenced background task
        assert len(plugin._bg_tasks) == 1
        await asyncio.wait_for(voice_started.wait(), timeout=1.0)

        allow_voice_finish.set()
        await asyncio.gather(*list(plugin._bg_tasks))
        assert len(plugin._bg_tasks) == 0
        assert len(real_event.sent) == 2
        voice_parts = _components(real_event.sent[1])
        assert isinstance(voice_parts[0], PLUGIN_MOD.Record)
        assert voice_parts[0].file == "https://audio.example/lemon.mp3"
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_rejects_unavailable_copyright_without_false_positive():
    plugin = _make_plugin()
    plugin.api.get_audio_url = AsyncMock(return_value=None)
    event = FakeEvent()

    try:
        result = await plugin.play_song(event, "Lemon")
        assert "VIP" in result or "版权" in result
        assert event.sent == []
        assert len(plugin._bg_tasks) == 0
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_validates_empty_name_not_found_and_network_error():
    plugin = _make_plugin()
    event = FakeEvent()

    try:
        empty_res = await plugin.play_song(event, "   ")
        assert "不能为空" in empty_res
        plugin.api.search_songs.assert_not_awaited()

        plugin.api.search_songs = AsyncMock(return_value=[])
        miss_res = await plugin.play_song(event, "不存在的歌名XYZ")
        assert "未找到" in miss_res
        assert event.sent == []

        plugin.api.search_songs = AsyncMock(
            side_effect=aiohttp.ClientError("connection refused")
        )
        err_res = await plugin.play_song(event, "Lemon")
        assert "无法连接" in err_res
        assert len(plugin._bg_tasks) == 0
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_cover_failure_still_sends_text_card_and_voice():
    plugin = _make_plugin()
    plugin.api.download_image = AsyncMock(side_effect=RuntimeError("cover timeout"))
    event = FakeEvent()

    try:
        result = await plugin.play_song(event, "Lemon")
        assert "Lemon" in result
        assert len(event.sent) == 1
        card_parts = _components(event.sent[0])
        assert len(card_parts) == 1
        assert isinstance(card_parts[0], PLUGIN_MOD.Plain)
        await asyncio.gather(*list(plugin._bg_tasks))
        assert len(event.sent) == 2
        assert isinstance(_components(event.sent[1])[0], PLUGIN_MOD.Record)
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_background_voice_failure_falls_back_to_link_card():
    async def _fail_voice(_record: Any) -> None:
        raise RuntimeError("OneBot payload too large")

    plugin = _make_plugin()
    event = FakeEvent(voice_hook=_fail_voice)

    try:
        await plugin.play_song(event, "Lemon")
        await asyncio.gather(*list(plugin._bg_tasks))
        assert len(plugin._bg_tasks) == 0
        # Card + fallback text message with direct audio URL and Netease song link
        assert len(event.sent) == 2
        fallback_parts = _components(event.sent[1])
        assert isinstance(fallback_parts[0], PLUGIN_MOD.Plain)
        assert "https://audio.example/lemon.mp3" in fallback_parts[0].text
        assert "https://music.163.com/#/song?id=12345" in fallback_parts[0].text
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_terminate_gracefully_cancels_inflight_background_voice_without_fallback():
    voice_started = asyncio.Event()
    never_finish = asyncio.Event()

    async def _hanging_voice(_record: Any) -> None:
        voice_started.set()
        await never_finish.wait()

    plugin = _make_plugin()
    event = FakeEvent(voice_hook=_hanging_voice)

    await plugin.play_song(event, "Lemon")
    await asyncio.wait_for(voice_started.wait(), timeout=1.0)
    assert len(plugin._bg_tasks) == 1

    await plugin.terminate()

    assert len(plugin._bg_tasks) == 0
    assert plugin.http_session.closed
    # Only the initial info card was sent; cancellation must NOT send a false fallback message
    assert len(event.sent) == 1


@pytest.mark.asyncio
async def test_play_song_handles_missing_details_and_card_send_error_without_orphan_task():
    plugin = _make_plugin()
    event = FakeEvent()

    try:
        plugin.api.get_song_details = AsyncMock(return_value=None)
        missing_res = await plugin.play_song(event, "Lemon")
        assert "无法获取" in missing_res
        assert len(plugin._bg_tasks) == 0

        # Restore details, fail info card send -> must not schedule orphaned voice upload
        plugin.api.get_song_details = AsyncMock(
            return_value={
                "id": 12345,
                "name": "Lemon",
                "ar": [{"name": "米津玄師"}],
                "al": {"name": "Lemon", "picUrl": ""},
                "dt": "invalid-dt",
            }
        )

        class _BrokenCardEvent:
            async def send(self, _chain: Any) -> None:
                raise RuntimeError("channel disconnected")

        broken_res = await plugin.play_song(_BrokenCardEvent(), "Lemon")
        assert "发送" in broken_res and "失败" in broken_res
        assert len(plugin._bg_tasks) == 0
    finally:
        await plugin.terminate()

