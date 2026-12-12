"""Unit tests for the 4D deterministic reranker, /cloudsearch fallback, and LLM play_song tool."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from _support import load_plugin

NM = load_plugin()


class _FakeResp:
    def __init__(self, payload, status: int = 200):
        self._payload = payload
        self.status = status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler
        self.urls: list[str] = []
        self.closed = False

    def get(self, url, **kwargs):
        self.urls.append(url)
        return self._handler(url)

    async def close(self):
        self.closed = True


class RerankerTests(unittest.TestCase):
    def test_4d_reranker_prefers_exact_artist_and_cjk_variant_over_cover(self):
        raw = [
            {
                "id": 101,
                "name": "届かない恋",
                "ar": [{"name": "某翻唱UP"}],
                "al": {"name": "翻唱合集"},
                "dt": 240000,
            },
            {
                "id": 202,
                "name": "届かない恋 '13",
                "alia": ["传达不到的爱恋"],
                "ar": [{"name": "上原れな", "alias": ["冬马和纱"]}],
                "al": {"name": "WHITE ALBUM2 Original Soundtrack"},
                "dt": 280000,
            },
        ]
        ranked = NM.rank_song_candidates(
            raw, song_name="届かない戀", artist="冬马和纱"
        )
        self.assertEqual(ranked[0].meta.song_id, 202)
        self.assertTrue(ranked[0].eligible)
        self.assertFalse(ranked[1].eligible)

    def test_version_tag_cross_script_and_strict_match(self):
        raw = [
            {
                "id": 1,
                "name": "Lemon",
                "ar": [{"name": "米津玄師"}],
                "al": {"name": "Lemon"},
                "dt": 255000,
            },
            {
                "id": 2,
                "name": "Lemon (ピアノ版)",
                "ar": [{"name": "米津玄師"}],
                "al": {"name": "Piano Covers"},
                "dt": 240000,
            },
        ]
        ranked = NM.rank_song_candidates(
            raw, song_name="Lemon", artist="米津玄師", version="piano", strict_match=True
        )
        self.assertEqual(ranked[0].meta.song_id, 2)
        self.assertTrue(ranked[0].version_matched)
        self.assertTrue(ranked[0].eligible)
        self.assertFalse(ranked[1].eligible)

    def test_cross_script_title_pair_relaxes_when_artist_matches(self):
        raw = [
            {
                "id": 9,
                "name": "Nocturne Op.9 No.2",
                "ar": [{"name": "Chopin", "alias": ["肖邦"]}],
                "al": {"name": "Nocturnes"},
                "dt": 270000,
            }
        ]
        ranked = NM.rank_song_candidates(raw, song_name="夜曲", artist="肖邦")
        self.assertTrue(ranked[0].eligible)
        self.assertTrue(ranked[0].cross_script_relaxed)

    def test_mixed_query_bonus_and_discovery_mode(self):
        raw = [
            {"id": 1, "name": "晴天", "ar": [{"name": "翻唱者"}], "al": {"name": "合集"}, "dt": 200000},
            {"id": 2, "name": "晴天", "ar": [{"name": "周杰伦"}], "al": {"name": "叶惠美"}, "dt": 269000},
        ]
        ranked = NM.rank_song_candidates(raw, song_name="晴天 周杰伦")
        self.assertEqual(ranked[0].meta.song_id, 2)

        disc = NM.rank_song_candidates(raw, song_name="", artist="周杰伦", discovery_mode=True)
        self.assertEqual(disc[0].meta.song_id, 2)
        self.assertTrue(disc[0].eligible)


class CloudSearchAndPlaySongTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_songs_prefers_cloudsearch_and_falls_back_silently(self):
        def handler(url: str):
            if "/cloudsearch" in url:
                return _FakeResp({"code": 500}, status=200)
            return _FakeResp(
                {"code": 200, "result": {"songs": [{"id": 7, "name": "Fallback"}]}}
            )

        sess = _FakeSession(handler)
        api = NM.NeteaseMusicAPI("http://127.0.0.1:3000", session=sess)
        songs = await api.search_songs("Fallback", 5)
        self.assertEqual([s["id"] for s in songs], [7])
        self.assertIn("/cloudsearch?", sess.urls[0])
        self.assertIn("/search?", sess.urls[1])

    async def test_play_song_top3_fallback_and_async_onebot_url_delivery(self):
        plugin = NM.Main(context=None, config={"quality": "hires", "send_cover": False})
        candidates = [
            {"id": 10, "name": "届かない恋", "ar": [{"name": "上原れな"}], "al": {"name": "OST"}, "dt": 250000},
            {"id": 20, "name": "届かない恋", "ar": [{"name": "上原れな"}], "al": {"name": "OST 2"}, "dt": 255000},
        ]
        plugin.api = SimpleNamespace(
            search_songs=AsyncMock(return_value=candidates),
            get_song_details=AsyncMock(
                side_effect=lambda sid: {
                    "id": sid,
                    "name": "届かない恋",
                    "ar": [{"name": "上原れな"}],
                    "al": {"name": f"OST-{sid}", "picUrl": ""},
                    "dt": 250000,
                }
            ),
            get_audio_url=AsyncMock(
                side_effect=[
                    NM.AudioResult(url=None, status="trial_only", info={}),
                    NM.AudioResult(
                        url="https://cdn.example/20.flac",
                        status="ok",
                        info={"level": "hires", "type": "flac", "br": 1920000},
                    ),
                ]
            ),
            download_image=AsyncMock(return_value=None),
        )
        bot = SimpleNamespace(send_group_msg=AsyncMock(), send_private_msg=AsyncMock())
        event = SimpleNamespace(
            bot=bot,
            send=AsyncMock(),
            get_platform_name=lambda: "aiocqhttp",
            get_self_id=lambda: "10001",
            is_private_chat=lambda: False,
            get_group_id=lambda: "20002",
            get_sender_id=lambda: "30003",
        )

        # Preview mode returns sorted list without playing
        preview = await plugin.play_song(event, song_name="届かない恋", artist="上原れな", preview_only=True)
        self.assertIn("未播放", preview)
        self.assertEqual(plugin.api.get_audio_url.await_count, 0)

        # Normal play skips trial_only candidate #10 and delivers #20 asynchronously via OneBot URL audio
        res = await plugin.play_song(event, song_name="届かない恋", artist="上原れな")
        self.assertIn("已播放《届かない恋》", res)
        self.assertIn("OST-20", res)
        await asyncio.gather(*list(plugin._bg_tasks))

        bot.send_group_msg.assert_awaited_once_with(
            group_id=20002,
            message=[{"type": "record", "data": {"file": "https://cdn.example/20.flac"}}],
            self_id="10001",
        )
        await plugin.terminate()


if __name__ == "__main__":
    unittest.main()
