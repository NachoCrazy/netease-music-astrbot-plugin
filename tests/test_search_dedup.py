"""离线单测：/点歌 命令阻断事件传播，以及命令/自然语言/平台重放防双回。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from _support import load_plugin

NM = load_plugin()


class _FakeSearchEvent:
    def __init__(
        self,
        message_str: str,
        message_id: str | None = None,
        *,
        session_id: str = "group_100000001",
        sender_id: str = "100000001",
    ) -> None:
        self.message_str = message_str
        self.message_obj = (
            SimpleNamespace(message_id=message_id) if message_id is not None else None
        )
        self._session_id = session_id
        self._sender_id = sender_id
        self._stopped = False
        self.send = AsyncMock()

    def get_session_id(self) -> str:
        return self._session_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def stop_event(self) -> None:
        self._stopped = True

    def is_stopped(self) -> bool:
        return self._stopped


def _sample_songs(count: int = 5) -> list[dict]:
    return [
        {
            "id": 1000 + i,
            "name": f"曲目{i}",
            "artists": [{"name": "歌手"}],
            "album": {"name": "专辑"},
            "duration": 210_000,
        }
        for i in range(1, count + 1)
    ]


@pytest.mark.asyncio
async def test_duplicate_song_list_prevented_across_command_and_nl_handlers():
    """同一事件先后命中 cmd_handler 与 natural_language_handler 时只发一次列表。"""
    plugin = NM.Main(context=None, config={"search_limit": 5})
    plugin.api = SimpleNamespace(search_songs=AsyncMock(return_value=_sample_songs()))

    try:
        # 1. cmd_handler 先触发，随后 natural_language_handler 命中同一事件
        ev1 = _FakeSearchEvent("点歌 晴天", "msg-dup-1")
        await plugin.cmd_handler(ev1, "晴天")
        await plugin.natural_language_handler(ev1)
        assert ev1.is_stopped() is True
        assert plugin.api.search_songs.await_count == 1
        assert ev1.send.await_count == 1

        # 2. 反向顺序：natural_language_handler 先触发，随后 cmd_handler 命中同一事件
        ev2 = _FakeSearchEvent("点歌 夜曲", "msg-dup-2")
        await plugin.natural_language_handler(ev2)
        await plugin.cmd_handler(ev2, "夜曲")
        assert ev2.is_stopped() is True
        assert plugin.api.search_songs.await_count == 2
        assert ev2.send.await_count == 1

        # 3. 平台重放相同 message_id 的新事件实例
        ev2_replay = _FakeSearchEvent("点歌 夜曲", "msg-dup-2")
        await plugin.cmd_handler(ev2_replay, "夜曲")
        assert plugin.api.search_songs.await_count == 2
        assert ev2_replay.send.await_count == 0

        # 4. 新 message_id 正常触发搜索
        ev3 = _FakeSearchEvent("点歌 七里香", "msg-dup-3")
        await plugin.cmd_handler(ev3, "七里香")
        assert plugin.api.search_songs.await_count == 3
        assert ev3.send.await_count == 1
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_empty_command_stops_event_and_clears_dedup_on_terminate():
    """空参数 /点歌 仍应停止事件继续传播，terminate 应清理防重状态。"""
    plugin = NM.Main(context=None, config={"search_limit": 5})
    plugin.api = SimpleNamespace(search_songs=AsyncMock(return_value=_sample_songs()))

    empty_ev = _FakeSearchEvent("/点歌", "msg-empty-1")
    await plugin.cmd_handler(empty_ev, "")
    assert empty_ev.is_stopped() is True
    assert empty_ev.send.await_count == 1
    assert plugin.api.search_songs.await_count == 0

    ev = _FakeSearchEvent("点歌 稻香", "msg-clean-1")
    await plugin.cmd_handler(ev, "稻香")
    assert len(plugin._recent_search_dispatches) == 1

    await plugin.terminate()
    assert plugin._recent_search_dispatches == {}
    assert plugin._handled_search_event_ids == {}


@pytest.mark.asyncio
async def test_distinct_events_without_message_id_do_not_false_dedup():
    """缺少 message_id 的独立事件连续搜索不会被误判为重复。"""
    plugin = NM.Main(context=None, config={"search_limit": 5})
    plugin.api = SimpleNamespace(search_songs=AsyncMock(return_value=_sample_songs()))

    try:
        for kw in ("晴天", "夜曲", "七里香"):
            ev = _FakeSearchEvent(f"点歌 {kw}", message_id=None)
            await plugin.cmd_handler(ev, kw)
            assert ev.send.await_count == 1
        assert plugin.api.search_songs.await_count == 3
    finally:
        await plugin.terminate()
