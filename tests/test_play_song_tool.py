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


def _cloud_song(
    song_id: int,
    name: str,
    artists: list[str],
    album: str = "测试专辑",
    *,
    dt: int = 240_000,
    alia: list[str] | None = None,
    tns: list[str] | None = None,
    artist_aliases: list[list[str]] | None = None,
) -> dict[str, Any]:
    ar = []
    for idx, artist_name in enumerate(artists):
        entry: dict[str, Any] = {"name": artist_name}
        if artist_aliases and idx < len(artist_aliases):
            entry["alias"] = artist_aliases[idx]
        ar.append(entry)
    item: dict[str, Any] = {
        "id": song_id,
        "name": name,
        "ar": ar,
        "al": {"name": album, "picUrl": f"https://img.example/{song_id}.jpg"},
        "dt": dt,
    }
    if alia:
        item["alia"] = alia
    if tns:
        item["tns"] = tns
    return item


def _make_detail_map(songs: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    return {int(song["id"]): dict(song) for song in songs}


@pytest.mark.asyncio
async def test_search_songs_prefers_cloudsearch_and_falls_back_to_legacy_search():
    calls: list[str] = []

    class _FakeResp:
        def __init__(self, payload: dict[str, Any], *, status: int = 200, fail: bool = False):
            self._payload = payload
            self.status = status
            self._fail = fail

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args: Any):
            return False

        def raise_for_status(self) -> None:
            if self._fail or self.status >= 400:
                raise aiohttp.ClientError(f"HTTP {self.status}")

        async def json(self) -> dict[str, Any]:
            return self._payload

    class _FakeSession:
        def __init__(self, mode: str):
            self.mode = mode

        def get(self, url: str) -> _FakeResp:
            calls.append(url)
            if "/cloudsearch?" in url:
                if self.mode == "cloud_ok":
                    return _FakeResp(
                        {"code": 200, "result": {"songs": [_cloud_song(1, "晴天", ["周杰伦"], "叶惠美")]}}
                    )
                if self.mode == "cloud_bad_code":
                    return _FakeResp({"code": 404, "result": {}})
                return _FakeResp({}, status=500, fail=True)
            return _FakeResp(
                {
                    "code": 200,
                    "result": {
                        "songs": [
                            {
                                "id": 2,
                                "name": "晴天",
                                "artists": [{"name": "周杰伦"}],
                                "album": {"name": "叶惠美"},
                                "duration": 269000,
                            }
                        ]
                    },
                }
            )

    api_ok = PLUGIN_MOD.NeteaseMusicAPI("http://127.0.0.1:3000", _FakeSession("cloud_ok"))
    res_ok = await api_ok.search_songs("晴天", 10)
    assert len(res_ok) == 1 and res_ok[0]["id"] == 1
    assert len(calls) == 1 and "/cloudsearch?" in calls[0]

    calls.clear()
    api_fb = PLUGIN_MOD.NeteaseMusicAPI("http://127.0.0.1:3000", _FakeSession("cloud_fail"))
    res_fb = await api_fb.search_songs("晴天", 10)
    assert len(res_fb) == 1 and res_fb[0]["id"] == 2
    assert len(calls) == 2 and "/cloudsearch?" in calls[0] and "/search?" in calls[1]

    calls.clear()
    api_bad_code = PLUGIN_MOD.NeteaseMusicAPI("http://127.0.0.1:3000", _FakeSession("cloud_bad_code"))
    res_bad = await api_bad_code.search_songs("晴天", 10)
    assert len(res_bad) == 1 and res_bad[0]["id"] == 2
    assert len(calls) == 2 and "/search?" in calls[1]


@pytest.mark.asyncio
async def test_play_song_reranks_requested_artist_above_popular_original_and_returns_quadruple():
    songs = [
        _cloud_song(101, "届かない恋", ["上原れな"], "届かない恋", dt=309_000),
        _cloud_song(
            102,
            "届かない恋",
            ["冬馬かずさ"],
            "WHITE ALBUM2 Original Soundtrack ~kazusa~",
            dt=311_000,
        ),
    ]
    details = _make_detail_map(songs)
    plugin = _make_plugin()
    plugin.api.search_songs = AsyncMock(return_value=songs)
    plugin.api.get_song_details = AsyncMock(side_effect=lambda sid: details[sid])
    plugin.api.get_audio_url = AsyncMock(return_value="https://audio.example/102.mp3")
    event = FakeEvent()

    try:
        result = await plugin.play_song(event, song_name="届かない恋", artist="冬馬かずさ")
        assert "届かない恋" in result
        assert "冬馬かずさ" in result
        assert "WHITE ALBUM2 Original Soundtrack ~kazusa~" in result
        assert "5:11" in result
        plugin.api.get_song_details.assert_awaited_once_with(102)
        await asyncio.gather(*list(plugin._bg_tasks))
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_classical_piano_pass2_supplement_and_album_version_match():
    piano_track = _cloud_song(
        201,
        "黒鍵のエチュード",
        ["松本あすか"],
        "WHITE ALBUM2 かずさクラシックピアノ集",
        dt=108_000,
    )
    details = _make_detail_map([piano_track])

    async def _search(keyword: str, limit: int):
        # Pass 1 with English "piano" yields empty; Pass 2 drops version and finds the JP album
        if "piano" in keyword.lower():
            return []
        return [piano_track]

    plugin = _make_plugin()
    plugin.api.search_songs = AsyncMock(side_effect=_search)
    plugin.api.get_song_details = AsyncMock(side_effect=lambda sid: details[sid])
    plugin.api.get_audio_url = AsyncMock(return_value="https://audio.example/201.mp3")
    event = FakeEvent()

    try:
        result = await plugin.play_song(
            event,
            song_name="黒鍵のエチュード",
            artist="松本あすか",
            version="piano",
        )
        assert "黒鍵のエチュード" in result
        assert "松本あすか" in result
        assert "かずさクラシックピアノ集" in result
        assert "1:48" in result
        assert "未显式标注" not in result
        assert plugin.api.search_songs.await_count == 2
        await asyncio.gather(*list(plugin._bg_tasks))
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_version_piano_beats_popular_vocal():
    songs = [
        _cloud_song(301, "届かない恋", ["上原れな"], "届かない恋", dt=309_000),
        _cloud_song(302, "届かない恋 (Piano version)", ["AQUAPLUS"], "WHITE ALBUM2 OST", dt=245_000),
    ]
    details = _make_detail_map(songs)
    plugin = _make_plugin()
    plugin.api.search_songs = AsyncMock(return_value=songs)
    plugin.api.get_song_details = AsyncMock(side_effect=lambda sid: details[sid])
    plugin.api.get_audio_url = AsyncMock(return_value="https://audio.example/302.mp3")
    event = FakeEvent()

    try:
        result = await plugin.play_song(event, song_name="届かない恋", version="piano")
        assert "Piano version" in result
        assert "AQUAPLUS" in result
        plugin.api.get_song_details.assert_awaited_once_with(302)
        await asyncio.gather(*list(plugin._bg_tasks))
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query_title", "query_artist", "cand_title", "cand_artist", "cand_album"),
    [
        ("肖邦黑键练习曲", "松本あすか", "黒鍵のエチュード", "松本あすか", "WHITE ALBUM2 かずさクラシックピアノ集"),
        ("悼念公主的帕凡舞曲", "松本あすか", "亡き王女の為のパヴァーヌ", "松本あすか", "WHITE ALBUM2 かずさクラシックピアノ集"),
        ("月光奏鸣曲", "Beethoven", "Moonlight Sonata", "Ludwig van Beethoven", "Piano Sonatas"),
    ],
)
async def test_play_song_allows_cross_script_classical_when_artist_matches_and_not_strict(
    query_title: str,
    query_artist: str,
    cand_title: str,
    cand_artist: str,
    cand_album: str,
):
    song = _cloud_song(401, cand_title, [cand_artist], cand_album, dt=185_000)
    plugin = _make_plugin()
    plugin.api.search_songs = AsyncMock(return_value=[song])
    plugin.api.get_song_details = AsyncMock(return_value=song)
    plugin.api.get_audio_url = AsyncMock(return_value="https://audio.example/401.mp3")
    event = FakeEvent()

    try:
        ok_res = await plugin.play_song(event, song_name=query_title, artist=query_artist)
        assert cand_title in ok_res
        assert cand_artist in ok_res
        await asyncio.gather(*list(plugin._bg_tasks))

        # strict_match=True must disable cross-script relaxation
        strict_event = FakeEvent()
        strict_res = await plugin.play_song(
            strict_event,
            song_name=query_title,
            artist=query_artist,
            strict_match=True,
        )
        assert "拦截" in strict_res or "未找到" in strict_res
        assert cand_title in strict_res
        assert strict_event.sent == []
        assert len(plugin._bg_tasks) == 0
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query_title", "query_artist", "wrong_song"),
    [
        # Kana query vs Latin title: NOT pure-Han cross-script -> MUST block!
        ("愛の夢 第3番", "冬馬かずさ", _cloud_song(501, "WHITE ALBUM", ["冬馬かずさ"], "OST ~kazusa~")),
        # Pure-Han with explicit movement number 3 missing from candidate -> MUST block!
        ("爱之梦 第3番", "冬馬かずさ", _cloud_song(502, "WHITE ALBUM", ["冬馬かずさ"], "OST ~kazusa~")),
        # Same-script Latin movement mismatch (Scarbo -> Ondine) -> MUST block!
        (
            "Scarbo",
            "Ravel",
            _cloud_song(503, "Gaspard de la nuit (M. 55): I. Ondine", ["Maurice Ravel"], "Ravel"),
        ),
        # Latin query vs JP/Latin unrelated title -> MUST block!
        ("WHITE ALBUM", "上原れな", _cloud_song(504, "After All ～綴る想い～", ["上原れな"], "WA2")),
        # Explicit artist missed -> MUST refuse substituting stranger!
        ("黑键练习曲", "松本あすか", _cloud_song(505, "肖邦黑键练习曲（Op.10 No.5）", ["田碧玉"], "钢琴曲")),
    ],
)
async def test_play_song_blocks_wrong_song_and_unmatched_explicit_artist(
    query_title: str,
    query_artist: str,
    wrong_song: dict[str, Any],
):
    plugin = _make_plugin()
    plugin.api.search_songs = AsyncMock(return_value=[wrong_song])
    event = FakeEvent()

    try:
        result = await plugin.play_song(event, song_name=query_title, artist=query_artist)
        assert "未找到" in result
        assert wrong_song["name"] in result
        assert event.sent == []
        assert len(plugin._bg_tasks) == 0
        plugin.api.get_audio_url.assert_not_awaited()
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_discovery_mode_for_artist_and_mood_piano():
    jay_songs = [
        _cloud_song(601, "晴天", ["周杰伦"], "叶惠美", dt=269_000),
        _cloud_song(602, "七里香", ["周杰伦"], "七里香", dt=299_000),
    ]
    piano_songs = [
        _cloud_song(611, "轻快节奏", ["某歌手"], "流行合集", dt=190_000),
        _cloud_song(612, "梦中的婚礼 (钢琴版)", ["理查德·克莱德曼"], "经典钢琴曲", dt=165_000),
    ]
    details = _make_detail_map(jay_songs + piano_songs)
    plugin = _make_plugin()
    plugin.api.get_song_details = AsyncMock(side_effect=lambda sid: details[sid])
    plugin.api.get_audio_url = AsyncMock(return_value="https://audio.example/ok.mp3")

    try:
        # 1. Explicit discovery_mode=True with empty song_name
        plugin.api.search_songs = AsyncMock(return_value=jay_songs)
        ev1 = FakeEvent()
        res1 = await plugin.play_song(ev1, song_name="", artist="周杰伦", discovery_mode=True)
        assert "晴天" in res1 and "周杰伦" in res1 and "叶惠美" in res1
        await asyncio.gather(*list(plugin._bg_tasks))

        # 2. Structural identity song_name == artist (0 hardcoded vocab)
        ev2 = FakeEvent()
        res2 = await plugin.play_song(ev2, song_name="周杰伦", artist="周杰伦")
        assert "晴天" in res2 and "周杰伦" in res2
        await asyncio.gather(*list(plugin._bg_tasks))

        # 3. Discovery mode with mood hint + version="piano"
        plugin.api.search_songs = AsyncMock(return_value=piano_songs)
        ev3 = FakeEvent()
        res3 = await plugin.play_song(ev3, song_name="轻快", version="piano", discovery_mode=True)
        assert "梦中的婚礼" in res3 and "经典钢琴曲" in res3
        await asyncio.gather(*list(plugin._bg_tasks))
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_generic_popularity_weight_prefers_original_qingtian():
    # Rank 0 original has a parenthetical subtitle "(2003)"; rank 4 obscure cover has bare title "晴天".
    # With artist=="" and version=="", rank weight 0..+12 keeps original #1 ahead of rank-4 cover.
    songs = [
        _cloud_song(701, "晴天 (2003)", ["周杰伦"], "叶惠美", dt=269_000),
        _cloud_song(702, "晴天 (Live)", ["歌手A"], "现场", dt=250_000),
        _cloud_song(703, "晴天 (吉他)", ["歌手B"], "吉他", dt=240_000),
        _cloud_song(704, "晴天 (女声)", ["歌手C"], "翻唱", dt=230_000),
        _cloud_song(705, "晴天", ["冷门素人"], "个人翻唱", dt=220_000),
    ]
    details = _make_detail_map(songs)
    plugin = _make_plugin()
    plugin.api.search_songs = AsyncMock(return_value=songs)
    plugin.api.get_song_details = AsyncMock(side_effect=lambda sid: details[sid])
    plugin.api.get_audio_url = AsyncMock(return_value="https://audio.example/701.mp3")
    event = FakeEvent()

    try:
        result = await plugin.play_song(event, song_name="晴天")
        assert "周杰伦" in result
        assert "叶惠美" in result
        plugin.api.get_song_details.assert_awaited_once_with(701)
        await asyncio.gather(*list(plugin._bg_tasks))
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_legacy_mixed_string_matches_artist_and_movement():
    wa2_songs = [
        _cloud_song(801, "届かない恋", ["上原れな"], "届かない恋", dt=309_000),
        _cloud_song(802, "届かない恋", ["冬馬かずさ"], "OST ~kazusa~", dt=311_000),
    ]
    ravel_songs = [
        _cloud_song(811, "Gaspard de la nuit (M. 55): I. Ondine", ["Maurice Ravel"], "Ravel", dt=380_000),
        _cloud_song(812, "Gaspard de la nuit (M. 55): III. Scarbo", ["Maurice Ravel"], "Ravel", dt=540_000),
    ]
    details = _make_detail_map(wa2_songs + ravel_songs)
    plugin = _make_plugin()
    plugin.api.get_song_details = AsyncMock(side_effect=lambda sid: details[sid])
    plugin.api.get_audio_url = AsyncMock(return_value="https://audio.example/mixed.mp3")

    try:
        plugin.api.search_songs = AsyncMock(return_value=wa2_songs)
        ev1 = FakeEvent()
        res1 = await plugin.play_song(ev1, "届かない恋 冬馬かずさ")
        assert "冬馬かずさ" in res1
        await asyncio.gather(*list(plugin._bg_tasks))

        plugin.api.search_songs = AsyncMock(return_value=ravel_songs)
        ev2 = FakeEvent()
        res2 = await plugin.play_song(ev2, "Gaspard de la nuit Scarbo Ravel")
        assert "Scarbo" in res2
        await asyncio.gather(*list(plugin._bg_tasks))

        # Legacy mixed query with Katakana version word ("届かない恋 ピアノ")
        piano_mix_songs = [
            _cloud_song(821, "届かない恋", ["上原れな"], "届かない恋", dt=309_000),
            _cloud_song(822, "届かない恋 (Piano version)", ["AQUAPLUS"], "WHITE ALBUM2 OST", dt=245_000),
        ]
        details.update(_make_detail_map(piano_mix_songs))
        plugin.api.search_songs = AsyncMock(return_value=piano_mix_songs)
        ev3 = FakeEvent()
        res3 = await plugin.play_song(ev3, "届かない恋 ピアノ")
        assert "Piano version" in res3 and "AQUAPLUS" in res3
        await asyncio.gather(*list(plugin._bg_tasks))
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_artist_matches_album_and_search_and_show_renders_cloudsearch_fields():
    piano_track = _cloud_song(
        851,
        "黒鍵のエチュード",
        ["松本あすか"],
        "WHITE ALBUM2 かずさクラシックピアノ集",
        dt=108_000,
    )
    plugin = _make_plugin()
    plugin.api.search_songs = AsyncMock(return_value=[piano_track])
    plugin.api.get_song_details = AsyncMock(return_value=piano_track)
    plugin.api.get_audio_url = AsyncMock(return_value="https://audio.example/851.mp3")

    class _SessionEvent(FakeEvent):
        def get_session_id(self) -> str:
            return "sess-1"

    event = _SessionEvent()
    try:
        # Artist filter can match album credit ("かずさクラシック")
        res = await plugin.play_song(event, song_name="黒鍵のエチュード", artist="かずさクラシック")
        assert "黒鍵のエチュード" in res and "松本あすか" in res
        await asyncio.gather(*list(plugin._bg_tasks))

        # Interactive search_and_show correctly formats /cloudsearch ar/al/dt items
        menu_event = _SessionEvent()
        await plugin.search_and_show(menu_event, "黒鍵")
        assert len(menu_event.sent) == 1
        menu_text = _components(menu_event.sent[0])[0].text
        assert "黒鍵のエチュード - 松本あすか 《WHITE ALBUM2 かずさクラシックピアノ集》 [1:48]" in menu_text
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_top3_vip_fallback_skips_unplayable_and_never_uses_ineligible():
    songs = [
        _cloud_song(901, "晴天", ["周杰伦"], "叶惠美 (VIP)", dt=269_000),
        _cloud_song(902, "晴天", ["周杰伦"], "精选集 (可播)", dt=269_000),
        _cloud_song(903, "晴天", ["陌生翻唱"], "翻唱集", dt=260_000),
    ]
    details = _make_detail_map(songs)

    async def _audio(sid: int, _q: str, _c: str):
        if sid == 901:
            return None
        return f"https://audio.example/{sid}.mp3"

    plugin = _make_plugin()
    plugin.api.search_songs = AsyncMock(return_value=songs)
    plugin.api.get_song_details = AsyncMock(side_effect=lambda sid: details[sid])
    plugin.api.get_audio_url = AsyncMock(side_effect=_audio)
    event = FakeEvent()

    try:
        res = await plugin.play_song(event, song_name="晴天", artist="周杰伦")
        assert "精选集 (可播)" in res
        assert plugin.api.get_audio_url.await_count == 2
        await asyncio.gather(*list(plugin._bg_tasks))

        # When ALL eligible candidates by 周杰伦 are VIP, must NOT fall through to 陌生翻唱 (903)
        plugin.api.get_audio_url = AsyncMock(return_value=None)
        ev_vip = FakeEvent()
        vip_res = await plugin.play_song(ev_vip, song_name="晴天", artist="周杰伦")
        assert "VIP" in vip_res or "版权" in vip_res
        assert "陌生翻唱" not in vip_res
        assert ev_vip.sent == []
        assert plugin.api.get_audio_url.await_count == 2
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_play_song_preview_only_and_strict_version_guard():
    songs = [
        _cloud_song(951, "届かない恋", ["上原れな"], "届かない恋", dt=309_000),
        _cloud_song(952, "届かない恋", ["冬馬かずさ"], "OST ~kazusa~", dt=311_000),
    ]
    details = _make_detail_map(songs)
    plugin = _make_plugin()
    plugin.api.search_songs = AsyncMock(return_value=songs)
    plugin.api.get_song_details = AsyncMock(side_effect=lambda sid: details[sid])
    event = FakeEvent()

    try:
        preview = await plugin.play_song(
            event, song_name="届かない恋", artist="冬馬かずさ", preview_only=True
        )
        assert "1. 《届かない恋》- 冬馬かずさ（专辑：OST ~kazusa~）[5:11]" in preview
        assert event.sent == []
        assert len(plugin._bg_tasks) == 0
        plugin.api.get_song_details.assert_not_awaited()
        plugin.api.get_audio_url.assert_not_awaited()

        # strict_match=True with missing version rejects cleanly
        strict_res = await plugin.play_song(
            event,
            song_name="届かない恋",
            artist="冬馬かずさ",
            version="piano",
            strict_match=True,
        )
        assert "严格匹配" in strict_res
        assert event.sent == []

        # strict_match=False with missing version plays matched artist + appends honest note
        soft_res = await plugin.play_song(
            event,
            song_name="届かない恋",
            artist="冬馬かずさ",
            version="piano",
            strict_match=False,
        )
        assert "冬馬かずさ" in soft_res and "未显式标注" in soft_res
        await asyncio.gather(*list(plugin._bg_tasks))
    finally:
        await plugin.terminate()


def test_conf_schema_astrbot_v4_compliance():
    """_conf_schema.json uses AstrBot description/hint fields and friendly quality dropdown labels."""
    import json

    schema_path = PLUGIN_PATH.parent / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    assert set(schema.keys()) == {"api_url", "quality", "search_limit", "cookie"}
    for key, meta in schema.items():
        assert "label" not in meta, f"{key} must not use unrecognized AstrBot field 'label'"
        assert isinstance(meta.get("description"), str) and 2 <= len(meta["description"]) <= 24
        assert isinstance(meta.get("hint"), str) and len(meta["hint"]) >= 10

    quality_meta = schema["quality"]
    expected_qualities = [
        "jymaster",
        "dolby",
        "sky",
        "jyeffect",
        "hires",
        "lossless",
        "exhigh",
        "higher",
        "standard",
    ]
    assert quality_meta["options"] == expected_qualities
    assert len(quality_meta["labels"]) == len(expected_qualities)
    assert quality_meta["default"] in quality_meta["options"]
    assert all("dolby" not in lbl or "杜比" in lbl for lbl in quality_meta["labels"])
    assert any("杜比" in lbl for lbl in quality_meta["labels"])
