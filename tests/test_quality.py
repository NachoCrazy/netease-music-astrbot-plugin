"""音质档位：中文标签、客户端别名、降级顺序。

原来的用例靠 AST 抽出 NeteaseMusicAPI 类单独 exec，合并 PR #19（惰性 session +
cookie 走请求头）和 PR #15（AudioResult + 解灰）之后，这个类已经依赖模块级辅助
函数，单独 exec 必然 NameError。这里改成走 tests/_support 的共享 harness，
断言尽量保持原意。
"""

import json
import unittest
from pathlib import Path

from _support import load_plugin

ROOT = Path(__file__).resolve().parents[1]
plugin = load_plugin()
API = plugin.NeteaseMusicAPI


class _Resp:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def json(self):
        return self._payload


class LevelSession:
    """按 level 路由的会话替身：记录请求过的档位与 headers。"""

    def __init__(self, ok_level=None, statuses=None):
        self.ok_level = ok_level
        self.statuses = statuses or {}
        self.calls = []      # [(level, url)]
        self.headers = []
        self.closed = False

    def get(self, url, **kwargs):
        level = url.split("level=")[1].split("&")[0]
        self.calls.append((level, url))
        self.headers.append(kwargs.get("headers"))
        status = self.statuses.get(level, 200)
        value = "https://cdn.example/a.mp3" if level == self.ok_level else None
        return _Resp(status, {"data": [{"url": value}]})

    def official_levels(self):
        return [lvl for lvl, url in self.calls if "unblock=true" not in url]


class QualityCodeTests(unittest.TestCase):
    def test_chinese_codes_and_client_aliases(self):
        aliases = ['Standard', 'Higher', 'HQ', 'SQ', 'Hi-Res', 'Spatial Audio',
                   'Dolby Atmos', 'Audio Vivid', 'Master', 'Surround Audio']
        self.assertEqual(len(API.QUALITY_LABELS), 10)
        for (code, chinese), alias in zip(API.QUALITY_LABELS.items(), aliases):
            with self.subTest(code=code):
                for value in (code.upper(), chinese, alias, alias.lower()):
                    self.assertEqual(API.normalize_quality(value), code)
                self.assertEqual(API.quality_label(code), chinese)
        self.assertEqual(API.normalize_quality(' Hi-Res '), 'hires')
        with self.assertRaises(ValueError):
            API.normalize_quality('not-a-quality')

    def test_ordinary_levels_never_upgrade(self):
        self.assertEqual(API.quality_candidates('标准'), ['standard'])
        self.assertEqual(API.quality_candidates('higher'), ['higher', 'standard'])
        self.assertEqual(
            API.quality_candidates('无损'),
            ['lossless', 'exhigh', 'higher', 'standard'],
        )

    def test_dropdown_labels_match_options(self):
        schema = json.loads((ROOT / '_conf_schema.json').read_text(encoding='utf-8'))
        quality = schema['quality']
        self.assertEqual(quality['options'], list(API.QUALITY_LABELS))
        self.assertEqual(quality['default'], 'exhigh')
        self.assertEqual(len(quality['labels']), 10)
        # PR #16 的约定：description 是标题，长说明放 hint
        self.assertEqual(quality['description'], '优先音质')
        self.assertIn('音质代码', quality['hint'])
        for label in quality['labels']:
            self.assertIn('（', label)
            self.assertTrue(any(unit in label for unit in ('kbps', 'kHz', '声道')))
        self.assertIn('44.1–48kHz / 16bit', quality['labels'][3])
        self.assertIn('48–192kHz / 24bit', quality['labels'][4])
        self.assertIn('最高 7.1.4 声道', quality['labels'][6])


class QualityProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_chinese_requests_use_api_codes(self):
        for code, label in API.QUALITY_LABELS.items():
            with self.subTest(code=code):
                session = LevelSession(ok_level=code)
                result = await API('http://api.test', session).get_audio_url(1, label)
                self.assertTrue(result.url)
                self.assertEqual(session.official_levels(), [code])
                # cookie 为空时不该塞一个空 Cookie 头
                self.assertTrue(all(h is None for h in session.headers))

    async def test_effect_formats_fall_back_to_ordinary_levels(self):
        session = LevelSession(ok_level='lossless', statuses={'sky': 403, 'hires': 404})
        result = await API('http://api.test', session).get_audio_url(1, 'Surround Audio')
        self.assertTrue(result.url)
        self.assertEqual(session.official_levels(), ['sky', 'hires', 'lossless'])

    async def test_unsupported_level_response_can_downgrade(self):
        session = LevelSession(ok_level='exhigh', statuses={'hires': 400, 'lossless': 403})
        result = await API('http://api.test', session).get_audio_url(1, 'Hi-Res')
        self.assertEqual(result.status, 'ok')
        self.assertEqual(session.official_levels(), ['hires', 'lossless', 'exhigh'])

    async def test_empty_missing_and_null_data(self):
        class NullSession(LevelSession):
            def get(self, url, **kwargs):
                self.calls.append((url.split("level=")[1].split("&")[0], url))
                self.headers.append(kwargs.get("headers"))
                return _Resp(200, {'data': []})

        session = NullSession()
        result = await API('http://api.test', session).get_audio_url(1, 'Master')
        self.assertIsNone(result.url)
        levels = session.official_levels()
        self.assertEqual(len(levels), len(set(levels)))

    async def test_all_levels_erroring_reports_upstream_down(self):
        # 合并 PR #15 后的契约：单档异常不再抛出，而是汇总成 upstream_error
        class BrokenSession(LevelSession):
            def get(self, url, **kwargs):
                self.calls.append((url.split("level=")[1].split("&")[0], url))
                self.headers.append(kwargs.get("headers"))
                raise RuntimeError("connection refused")

        result = await API('http://api.test', BrokenSession()).get_audio_url(1, 'hires')
        self.assertIsNone(result.url)
        self.assertEqual(result.status, 'upstream_error')


class CardQualityTests(unittest.IsolatedAsyncioTestCase):
    async def test_card_shows_actual_quality_and_still_sends_voice(self):
        main = plugin.Main(context=None, config={'quality': 'jymaster'})
        sent = []

        async def send(chain):
            sent.append(chain)

        class _API:
            async def download_image(self, url):
                return None

        main.api = _API()
        await main._send_song_messages(
            type('Ev', (), {'send': staticmethod(send)})(), 1, 'song', 'artist',
            'album', '1:00', '', 'https://cdn.example/a.mp3',
            {'level': 'exhigh', 'type': 'mp3', 'br': 320000},
        )
        self.assertIn('极高（exhigh） / mp3 320k', sent[0].components[0].text)
        self.assertEqual(len(sent), 2)  # 信息卡 + 语音


if __name__ == '__main__':
    unittest.main()
