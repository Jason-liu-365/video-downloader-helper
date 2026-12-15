"""Offline regression suite for 视频下载不求人."""
from __future__ import annotations

import http.client
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import credentials as creds
import downloader as dl
import engines as eng
import sources as src

DY = 'https://www.douyin.com/video/7123456789012345678'
XHS = 'https://www.xiaohongshu.com/discovery/item/abcd0123abcd0123abcd0123?xsec_token=ab%2Bc%3D&ref=1'
BILI = 'https://m.bilibili.com/video/BV1xx411c7mD/?p=2'
WX = 'https://weixin.qq.com/sph/abc'
MEDIA = 'https://cdn.example.com/asset.mp4?sig=abc%3D'
COVER = 'https://img.example.com/cover.jpg'
BASE = 'https://configured.example.com'


class Reply(io.BytesIO):
    def __init__(self, data=b'', code=200, **headers):
        super().__init__(data)
        self.status = code
        self.headers = headers

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class InputsTests(unittest.TestCase):
    def test_text_detection(self):
        self.assertEqual(src.parse('分享这个 ' + DY + '。 复制到抖音'), ('douyin', DY))
        self.assertEqual(src.parse('推荐 https://xhslink.com/a/TesT123 ，复制本条')[0], 'xiaohongshu')
        self.assertEqual(src.parse(WX)[0], 'wechat_channels')
        self.assertEqual(src.parse(BILI)[0], 'bilibili')
        self.assertEqual(src.parse('https://channels.weixin.qq.com/finder/feed?id=123')[0], 'wechat_channels')

    def test_normalize(self):
        self.assertEqual(src.normalize('xiaohongshu', XHS), XHS.replace('/discovery/item/', '/explore/'))
        self.assertEqual(src.normalize('bilibili', BILI), 'https://www.bilibili.com/video/BV1xx411c7mD?p=2')
        self.assertEqual(src.normalize('douyin', 'https://www.iesdouyin.com/share/video/7123456789012345678/'), DY)
        self.assertEqual(src.normalize('douyin', 'https://www.douyin.com/?modal_id=7123456789012345678&foo=1'), DY)
        with self.assertRaisesRegex(src.Problem, '图文'):
            src.normalize('douyin', 'https://www.douyin.com/note/7123456789012345678')

    def test_short_links(self):
        for p, short_url, long_url in [
            ('douyin', 'https://v.douyin.com/abc/', DY),
            ('bilibili', 'https://b23.tv/abc', BILI),
            ('xiaohongshu', 'https://xhslink.com/a/abc', XHS),
        ]:
            with patch.object(src, 'request', return_value=Reply(code=302, Location=long_url)):
                self.assertEqual(src.expand(p, short_url), src.normalize(p, long_url))
        with patch.object(src, 'request', return_value=Reply(code=302, Location='https://localhost/')), self.assertRaises(src.Problem):
            src.expand('bilibili', 'https://b23.tv/abc')

    def test_reject_invalid_and_ssrf(self):
        for bad in [
            'https://mp.weixin.qq.com/s/post',
            'https://www.bilibili.com.evil.example/video/BV1xx411c7mD',
            'https://www.douyin.com@bad.example/',
            'http://10.1.1.1',
            'file:///windows/file',
            '',
            DY + ' ' + XHS,
        ]:
            with self.assertRaises(src.Problem):
                src.parse(bad)
        with patch.object(src.socket, 'getaddrinfo', return_value=[(0, 0, 0, '', ('127.0.0.1', 443))]), self.assertRaises(src.Problem):
            src.public_ip('example.org', 443)
        # Bilibili MCDN/PCDN media URLs carry custom ports like :8082 / :4483, whereas user URLs reject them.
        bili_cdn = 'https://xy171x43x247x54xy.mcdn.bilivideo.cn:8082/v.mp4'
        self.assertEqual(src.media_url(bili_cdn), bili_cdn)
        with self.assertRaises(src.Problem):
            src.validate('https://www.bilibili.com:8082/video/BV1xx411c7mD')

    def test_safe_filename(self):
        name = src.safe_filename('douyin', '测试<>:"/\\|?*标题   第一集')
        self.assertTrue(name.startswith('抖音_测试 标题 第一集_'))
        self.assertTrue(name.endswith('.mp4'))
        for bad_ch in '<>:"/\\|?*':
            self.assertNotIn(bad_ch, name)

    def test_wx_yuanbao_and_adapter_and_decrypt(self):
        yb_resp = Reply(json.dumps({'code': 0, 'data': {'playable_url': 'https://channels.weixin.qq.com/feed?token=tok1&eid=exp1', 'desc': '测试视频号'}}).encode())
        feed_resp = Reply(json.dumps({'errCode': 0, 'data': {'authorInfo': {'nickname': '作者甲'}, 'feedInfo': {'originVideoUrl': MEDIA + '&encfilekey=12345', 'videoUrl': MEDIA + '&v=2&encfilekey=12345', 'coverUrl': COVER, 'duration': 32000, 'description': '视频号标题'}}}).encode(), code=201)
        with patch.object(src, 'request', side_effect=[yb_resp, feed_resp]):
            res = src.channels_via_yuanbao(WX, 'yb_cookie=1')
            self.assertEqual(res['title'], '视频号标题')
            self.assertEqual(res['author'], '作者甲')
            self.assertEqual(res['cover_url'], COVER)
            self.assertEqual(res['duration'], 32)
            self.assertEqual(len(res['streams']), 2)
            self.assertEqual(res['decrypt_key'], '12345')

        adapter_payload = {'data': {'profile': {'media': {'download_url': MEDIA, 'decrypt_key': '777'}}}}
        with patch.object(src, 'request', return_value=Reply(json.dumps(adapter_payload).encode())):
            res2 = src.channels(WX, BASE, 'secret-token')
            self.assertEqual(res2['urls'], [MEDIA])
            self.assertEqual(res2['decrypt_key'], '777')

        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / 'enc.bin'
            plain = b'ftypmp42' * 20
            sample.write_bytes(plain)
            src.decrypt_wechat_channels_file(sample, '99887766')
            self.assertNotEqual(sample.read_bytes(), plain)
            src.decrypt_wechat_channels_file(sample, '99887766')
            self.assertEqual(sample.read_bytes(), plain)

    def test_multi_quality_extraction(self):
        detail = {
            'desc': '测试抖音多档位',
            'author': {'nickname': '抖音作者'},
            'video': {
                'duration': 15200,
                'cover': {'url_list': [COVER]},
                'play_addr': {'width': 1080, 'height': 1920, 'url_list': ['https://v11.douyinvod.com/fallback.mp4']},
                'bit_rate': [
                    {'is_h265': 1, 'bit_rate': 5000000, 'play_addr': {'width': 2160, 'height': 3840, 'data_size': 9000000, 'url_list': ['https://v11.douyinvod.com/4k.mp4']}},
                    {'is_h265': 0, 'bit_rate': 2000000, 'play_addr': {'width': 1080, 'height': 1920, 'data_size': 4000000, 'url_list': ['https://v11.douyinvod.com/1080.mp4']}},
                    {'is_h265': 0, 'bit_rate': 1000000, 'play_addr': {'width': 720, 'height': 1280, 'data_size': 2000000, 'url_list': ['https://v11.douyinvod.com/720.mp4']}},
                ],
            },
        }
        options, default_id, title, author, covers, duration = eng._extract_douyin_meta_and_qualities(detail)
        self.assertEqual(title, '测试抖音多档位')
        self.assertEqual(author, '抖音作者')
        self.assertEqual(covers, [COVER])
        self.assertEqual(duration, 15)
        self.assertEqual(len(options), 3)
        self.assertEqual(options[0].label, '4K 超清')
        self.assertEqual(options[0].codec, 'H.265')
        rec = next(q for q in options if q.id == default_id)
        self.assertEqual(rec.codec, 'H.264')
        self.assertEqual(rec.label, '1080P 高清')

        v1080 = {'url': MEDIA + '&v=1080', 'vcodec': 'avc1', 'acodec': 'none', 'width': 1920, 'height': 1080, 'tbr': 2000}
        v720 = {'url': MEDIA + '&v=720', 'vcodec': 'avc1', 'acodec': 'none', 'width': 1280, 'height': 720, 'tbr': 1000}
        a = {'url': MEDIA + '&a=1', 'vcodec': 'none', 'acodec': 'mp4a', 'ext': 'm4a', 'tbr': 128}
        b_opts, _, _, _, _, _ = eng._pick_ytdlp_qualities({'title': 'B站视频', 'formats': [a, v720, v1080]}, 'bilibili')
        self.assertEqual(len(b_opts), 2)
        self.assertEqual(b_opts[0].label, '1080P 高清')

    def test_brand_and_no_internal_jargon(self):
        html = (src.ROOT / 'index.html').read_text('utf-8')
        readme = (src.ROOT / '使用说明.txt').read_text('utf-8')
        self.assertIn('视频下载不求人', html)
        self.assertIn('视频下载不求人', readme)
        for widget_id in ('ybPlainCookie', 'copyYbKey', 'resultYbCookie', 'copyResultYbKey'):
            self.assertIn(widget_id, html)
        for forbidden in ('04项目', '04主系统', 'douyin_cookie.json', 'xiaohongshu_cookie.json', 'get_parse_result'):
            self.assertNotIn(forbidden, html)
            self.assertNotIn(forbidden, readme)


class CredentialsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for key, val in [
            ('CREDS_DIR', root / 'credentials'),
            ('STATE_DIR', root / '.local'),
            ('CONFIG_FILE', root / '.local' / 'config.json'),
            ('PROFILES_DIR', root / '.local' / 'profiles'),
        ]:
            p = patch.object(creds, key, val)
            p.start()
            self.addCleanup(p.stop)

    def test_cookie_formats_and_redaction(self):
        s1 = creds.parse_cookie_input('Cookie: SESSDATA=abc123; bili_jct=xyz', '.bilibili.com')
        self.assertEqual(len(s1['cookies']), 2)
        raw_json = json.dumps({'cookies': [{'name': 'sessionid', 'value': 'secret_dy', 'domain': '.douyin.com', 'path': '/'}]})
        count = creds.save_platform_cookie('douyin', raw_json)
        self.assertEqual(count, 1)

        creds.save_config({'wechat_yuanbao_cookie': 'yb_secret=999', 'bilibili_cookie': 'SESSDATA=secret_bili'})
        summary = creds.public_summary()
        serialized = json.dumps(summary, ensure_ascii=False)
        self.assertTrue(summary['hasDouyinCookie'])
        self.assertTrue(summary['hasYuanbaoCookie'])
        self.assertTrue(summary['hasBilibiliCookie'])
        for secret in ('secret_dy', 'yb_secret=999', 'secret_bili'):
            self.assertNotIn(secret, serialized)

    def test_yuanbao_login_cookie_detection(self):
        guest_only = [
            {'name': '_qimei_uuid42', 'value': '1', 'domain': '.tencent.com'},
            {'name': '_TDID_CK', 'value': '2', 'domain': 'yuanbao.tencent.com'},
            {'name': '561553b295037d16', 'value': '3', 'domain': 'yuanbao.tencent.com'},
        ]
        self.assertFalse(creds._has_required_login_cookies('wechat_channels', guest_only, on_close=True))
        logged_in = [*guest_only, {'name': 'hy_token', 'value': 'tok', 'domain': 'yuanbao.tencent.com'}]
        self.assertTrue(creds._has_required_login_cookies('wechat_channels', logged_in, on_close=False))


class LoopbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for mod, key, val in [
            (src, 'STATE', root / '.local'),
            (src, 'CREDS', root / 'credentials'),
            (src, 'OUT', root / '下载视频'),
            (creds, 'STATE_DIR', root / '.local'),
            (creds, 'CREDS_DIR', root / 'credentials'),
            (creds, 'CONFIG_FILE', root / '.local' / 'config.json'),
            (creds, 'PROFILES_DIR', root / '.local' / 'profiles'),
            (dl, 'OUT', root / '下载视频'),
            (dl, 'STATE', root / '.local'),
            (dl, 'HISTORY_FILE', root / '.local' / 'history.json'),
            (app, 'ST', dict(app.ST)),
        ]:
            ctx = patch.object(mod, key, val)
            ctx.start()
            self.addCleanup(ctx.stop)
        app.INSPECT_CACHE.clear()
        app.initialize()
        self.server = app.http.server.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, path='state', data=None, **headers):
        c = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        c.request(
            'GET' if data is None else 'POST',
            '/api/' + path,
            None if data is None else json.dumps(data),
            {'X-Local-Token': app.KEY, 'Content-Type': 'application/json', **headers},
        )
        with c.getresponse() as r:
            return r.status, json.loads(r.read())

    def test_csrf_and_settings_redaction(self):
        for h in [{'Host': 'wrong.host'}, {'Origin': 'https://foreign.example.com'}, {'X-Local-Token': 'bad'}]:
            self.assertEqual(self.call('inspect', {'text': DY}, **h)[0], 403)
        self.assertEqual(self.call()[0], 200)
        self.assertEqual(self.call('inspect', {'text': WX})[0], 400)

        code, body = self.call('settings', {'wechatYuanbaoCookie': 'yb_val=secret1', 'wechatApiBase': BASE, 'wechatApiToken': 'tok-secret'})
        self.assertEqual(code, 200)
        self.assertTrue(body['state']['config']['hasYuanbaoCookie'])
        self.assertTrue(body['state']['config']['hasWechatApiToken'])
        self.assertNotIn('secret1', json.dumps(body))
        self.assertNotIn('tok-secret', json.dumps(body))

    def test_path_traversal_blocked(self):
        for ep in ('open-folder', 'open-file', 'delete-file'):
            code, body = self.call(ep, {'filename': '../app.py'})
            self.assertEqual(code, 400)
            self.assertFalse(body['ok'])

    def test_delete_file_and_history_cleanup(self):
        dl.OUT.mkdir(parents=True, exist_ok=True)
        target = dl.OUT / 'sample_del.mp4'
        target.write_bytes(b'test-mp4')
        dl.append_history({'filename': 'sample_del.mp4', 'platform': 'douyin', 'title': '测试', 'size': 8, 'savedAt': '2026-12-14 18:00:00'})
        with patch.object(app.os, 'startfile', create=True) as mock_start:
            code_open, _ = self.call('open-file', {'filename': 'sample_del.mp4'})
            self.assertEqual(code_open, 200)
            mock_start.assert_called_once()
        code, body = self.call('delete-file', {'filename': 'sample_del.mp4'})
        self.assertEqual(code, 200)
        self.assertFalse(target.exists())
        self.assertEqual(body['state']['history'], [])

    def test_yuanbao_cookie_export_requires_token(self):
        for bad_hdr in [{'Host': 'wrong.host'}, {'Origin': 'https://foreign.example.com'}, {'X-Local-Token': 'bad'}]:
            self.assertEqual(self.call('yuanbao-cookie', **bad_hdr)[0], 403)

        code, body = self.call('yuanbao-cookie')
        self.assertEqual(code, 200)
        self.assertEqual(body['cookie'], '')

        code_set, body_set = self.call('settings', {'wechatYuanbaoCookie': 'hy_token=abc; hy_user=123'})
        self.assertEqual(code_set, 200)
        self.assertNotIn('hy_token=abc', json.dumps(body_set))

        code_get, body_get = self.call('yuanbao-cookie')
        self.assertEqual(code_get, 200)
        self.assertEqual(body_get['cookie'], 'hy_token=abc; hy_user=123')

        code_clr, _ = self.call('settings', {'clearYuanbaoCookie': True})
        self.assertEqual(code_clr, 200)
        self.assertEqual(self.call('yuanbao-cookie')[1]['cookie'], '')

    @unittest.skipUnless(eng.ffmpeg(), 'FFmpeg not installed')
    def test_two_step_inspect_cover_and_download(self):
        ff = eng.ffmpeg()
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / 'clip.mp4'
            subprocess.run(
                [ff, '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=64x64:d=0.4', '-f', 'lavfi', '-i', 'anullsrc=r=44100:cl=mono', '-t', '0.4', '-c:v', 'libx264', '-c:a', 'aac', str(sample)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            mp4_bytes = sample.read_bytes()

        inspected = eng.InspectedVideo(
            inspect_id='abcd1234ef567890',
            platform='douyin',
            source_url=DY,
            title='两步式测试视频',
            author='测试作者',
            cover_url=COVER,
            duration=12,
            referer='https://www.douyin.com/',
            headers={'User-Agent': src.UA, 'Referer': 'https://www.douyin.com/'},
            qualities=[
                eng.QualityOption('q1', '4K 超清', '2160x3840', 'H.265', '超清省流', len(mp4_bytes), False, [MEDIA + '&q=4k']),
                eng.QualityOption('q2', '1080P 高清', '1080x1920', 'H.264', '通用兼容', len(mp4_bytes), True, [MEDIA + '&q=1080']),
            ],
            default_quality_id='q2',
        )

        with patch.object(eng, 'inspect_video', return_value=inspected):
            code, _ = self.call('inspect', {'text': DY})
            self.assertEqual(code, 200)
            st = {}
            for _ in range(30):
                _, st = self.call('state')
                if st['state']['phase'] != 'working':
                    break
                time.sleep(0.05)
            self.assertEqual(st['state']['phase'], 'ready')
            pv = st['state']['preview']
            self.assertEqual(pv['title'], '两步式测试视频')
            self.assertEqual(len(pv['qualities']), 2)
            self.assertNotIn('cover_url', json.dumps(pv))
            self.assertNotIn(MEDIA, json.dumps(pv))

        with patch.object(src, 'request', return_value=Reply(b'\xff\xd8\xff\xe0img', **{'Content-Type': 'image/jpeg'})):
            c = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
            c.request('GET', '/api/cover/' + inspected.inspect_id, headers={'Host': f'127.0.0.1:{self.server.server_port}'})
            with c.getresponse() as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.read(), b'\xff\xd8\xff\xe0img')

        with patch.object(dl, 'request', return_value=Reply(mp4_bytes, **{'Content-Type': 'video/mp4', 'Content-Length': str(len(mp4_bytes))})):
            code, _ = self.call('download', {'inspectId': inspected.inspect_id, 'qualityId': 'q1'})
            self.assertEqual(code, 200)
            st = {}
            for _ in range(40):
                _, st = self.call('state')
                if st['state']['phase'] != 'working':
                    break
                time.sleep(0.05)
            self.assertEqual(st['state']['phase'], 'done')
            self.assertTrue((dl.OUT / st['state']['filename']).is_file())


if __name__ == '__main__':
    unittest.main()
