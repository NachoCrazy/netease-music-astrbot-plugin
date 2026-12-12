"""Hermetic unit tests for cookie header transport, null-JSON safety,
GreedyStr command default, connect-bounded timeouts, lazy ClientSession,
and safe terminate() lifecycle.
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
import types
from pathlib import Path
from typing import Any

import aiohttp
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_main():
    mod_name = "netease_music_upstream_pr_hardening_main"
    if mod_name in sys.modules:
        return sys.modules[mod_name]

    def _reg(name: str) -> types.ModuleType:
        m = types.ModuleType(name)
        sys.modules[name] = m
        return m

    if "astrbot" not in sys.modules:
        _reg("astrbot")
        api = _reg("astrbot.api")
        event_mod = _reg("astrbot.api.event")
        comp_mod = _reg("astrbot.api.message_components")
        _reg("astrbot.core")
        _reg("astrbot.core.message")
        mer_mod = _reg("astrbot.core.message.message_event_result")
        _reg("astrbot.core.star")
        _reg("astrbot.core.star.filter")
        cmd_mod = _reg("astrbot.core.star.filter.command")

        class _Logger:
            def info(self, *args, **kwargs):
                pass

            def warning(self, *args, **kwargs):
                pass

            def error(self, *args, **kwargs):
                pass

        class _Star:
            def __init__(self, context):
                self.context = context

        class _Filter:
            @staticmethod
            def command(*args, **kwargs):
                return lambda fn: fn

            @staticmethod
            def regex(*args, **kwargs):
                return lambda fn: fn

        class _MessageChain:
            def __init__(self, chain):
                self.chain = list(chain)

        class _Plain:
            def __init__(self, text: str):
                self.text = text

        class _Image:
            def __init__(self, b64: str):
                self.b64 = b64

            @classmethod
            def fromBase64(cls, b64: str):
                return cls(b64)

        class _Record:
            def __init__(self, file: str):
                self.file = file

        class _GreedyStr(str):
            pass

        api.logger = _Logger()
        api.star = types.SimpleNamespace(Star=_Star)
        event_mod.AstrMessageEvent = object
        event_mod.filter = _Filter
        comp_mod.Plain = _Plain
        comp_mod.Image = _Image
        comp_mod.Record = _Record
        mer_mod.MessageChain = _MessageChain
        cmd_mod.GreedyStr = _GreedyStr

    spec = importlib.util.spec_from_file_location(mod_name, REPO_ROOT / "main.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


NM = _load_main()


class FakeResponse:
    def __init__(self, payload: Any = None, status: int = 200, body: bytes = b""):
        self._payload = payload
        self.status = status
        self._body = body

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=types.SimpleNamespace(real_url="http://mock/"),
                history=(),
                status=self.status,
                message=f"HTTP {self.status}",
            )

    async def json(self):
        return self._payload

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def get(self, url: str, *, headers=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "timeout": timeout})
        return self.handler(url, headers, timeout)

    async def close(self):
        self.closed = True


class FakeEvent:
    def __init__(self, message_str: str = "", session_id: str = "s1"):
        self.message_str = message_str
        self._session_id = session_id
        self.sent: list[Any] = []
        self.stopped = False

    def get_session_id(self):
        return self._session_id

    def stop_event(self):
        self.stopped = True

    async def send(self, msg_chain):
        self.sent.append(msg_chain)


@pytest.mark.asyncio
async def test_cookie_sent_in_http_header_never_in_get_query():
    assert NM._cookie_headers("MUSIC_U=abc;__csrf=xyz;") == {
        "Cookie": "MUSIC_U=abc; __csrf=xyz"
    }
    assert NM._cookie_headers("MUSIC_U=abc; __csrf=xyz\r\nEvil: 1") == {
        "Cookie": "MUSIC_U=abc; __csrf=xyz"
    }
    assert NM._cookie_headers("MUSIC_U=abc; __csrf=xyz\r\nEvil: a=1") == {
        "Cookie": "MUSIC_U=abc; __csrf=xyz"
    }
    assert NM._cookie_headers("  ; ; \r\n ") is None

    secret = "MUSIC_U=secret_vip_value;__csrf=abc&foo=bar;\r\nEvil: 1"
    session = FakeSession(
        lambda u, h, t: FakeResponse(
            {"data": [{"url": "https://cdn.example/song.mp3"}]}
        )
    )
    api = NM.NeteaseMusicAPI("http://127.0.0.1:3000", session=session)
    result = await api.get_audio_url(12345, "exhigh", cookie=secret)
    assert result.status == "ok"
    assert result.url == "https://cdn.example/song.mp3"
    assert len(session.calls) == 1
    req = session.calls[0]
    assert "cookie=" not in req["url"].lower()
    assert "secret_vip_value" not in req["url"]
    assert req["headers"] == {"Cookie": "MUSIC_U=secret_vip_value; __csrf=abc&foo=bar"}
    assert req["timeout"] is NM.DEFAULT_REQUEST_TIMEOUT
    assert req["timeout"].connect == 10
    assert req["timeout"].sock_connect == 10


@pytest.mark.asyncio
async def test_null_json_fields_do_not_crash_api_or_rendering():
    def handler(url, headers, timeout):
        if "/search" in url:
            return FakeResponse({"result": None})
        if "/song/detail" in url:
            return FakeResponse({"songs": []})
        if "/song/url/v1" in url:
            return FakeResponse({"data": []})
        return FakeResponse(None)

    api = NM.NeteaseMusicAPI("http://127.0.0.1:3000", session=FakeSession(handler))
    assert await api.search_songs("test", 5) == []
    assert await api.get_song_details(1) is None
    # 契约已从"字符串或 None"变成 AudioResult：无可用音源时 url 必须为空
    audio = await api.get_audio_url(1, "exhigh")
    assert audio.url is None
    assert audio.status in {"unavailable", "unblock_failed"}

    plugin = NM.Main(context=None, config={})
    plugin.api = NM.NeteaseMusicAPI(
        "http://127.0.0.1:3000",
        session=FakeSession(
            lambda u, h, t: FakeResponse(
                {
                    "result": {
                        "songs": [
                            {
                                "id": 7,
                                "name": "Song",
                                "artists": None,
                                "album": None,
                                "duration": None,
                            }
                        ]
                    }
                }
            )
        ),
    )
    ev = FakeEvent()
    await plugin.search_and_show(ev, "Song")
    assert len(ev.sent) == 1
    text = ev.sent[0].chain[0].text
    assert "未知歌手" in text and "未知专辑" in text and "[0:00]" in text


@pytest.mark.asyncio
async def test_cmd_handler_uses_greedystr_with_empty_default():
    sig = inspect.signature(NM.Main.cmd_handler)
    assert sig.parameters["keyword"].default == ""
    assert "GreedyStr" in str(sig.parameters["keyword"].annotation)

    plugin = NM.Main(context=None, config={})
    ev = FakeEvent()
    await plugin.cmd_handler(ev)
    assert len(ev.sent) == 1
    assert "/点歌" in ev.sent[0].chain[0].text


@pytest.mark.asyncio
async def test_lazy_session_creation_and_safe_terminate():
    plugin = NM.Main(context=None, config={"api_url": "http://127.0.0.1:3000"})
    assert plugin.http_session is None

    # Safe terminate before initialize()
    await plugin.terminate()
    assert plugin.http_session is None

    await plugin.initialize()
    sess = plugin.http_session
    assert isinstance(sess, aiohttp.ClientSession)
    assert not sess.closed
    assert plugin.cleanup_task is not None

    await plugin.terminate()
    assert sess.closed
    assert plugin.http_session is None
    assert plugin.cleanup_task is None


@pytest.mark.asyncio
async def test_play_selected_song_handles_null_detail_fields_and_empty_cookie():
    def handler(url, headers, timeout):
        if "/song/detail" in url:
            return FakeResponse(
                {
                    "songs": [
                        {"id": 7, "name": "Song", "ar": None, "al": None, "dt": None}
                    ]
                }
            )
        if "/song/url/v1" in url:
            assert headers is None
            assert "cookie=" not in url.lower()
            return FakeResponse({"data": [{"url": "https://cdn.example/7.mp3"}]})
        return FakeResponse({})

    plugin = NM.Main(context=None, config={"cookie": ""})
    plugin.api = NM.NeteaseMusicAPI(
        "http://127.0.0.1:3000", session=FakeSession(handler)
    )
    plugin.song_cache["s1_1"] = [{"id": 7, "name": "Song"}]
    ev = FakeEvent(session_id="s1")
    await plugin.play_selected_song(ev, "s1_1", 1)
    assert len(ev.sent) == 2
    assert "未知歌手" in ev.sent[0].chain[0].text
    assert "未知专辑" in ev.sent[0].chain[0].text
    assert "0:00" in ev.sent[0].chain[0].text
    assert ev.sent[1].chain[0].file == "https://cdn.example/7.mp3"


@pytest.mark.asyncio
async def test_number_selection_respects_cached_song_count():
    plugin = NM.Main(context=None, config={"search_limit": 20})
    plugin.song_cache["s1_1"] = [{"id": 1}, {"id": 2}]
    plugin.waiting_users["s1"] = {"key": "s1_1", "expire": NM.time.time() + 60}
    ev = FakeEvent(message_str="5", session_id="s1")
    await plugin.number_selection_handler(ev)
    assert not ev.stopped
    assert "s1" in plugin.waiting_users
