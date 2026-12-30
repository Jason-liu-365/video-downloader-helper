"""URL validation, short-link expansion, filename sanitization, and WeChat Channels resolution/decryption."""
from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import re
import secrets
import socket
import time
import urllib.parse as U
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / '下载视频'
CREDS = ROOT / 'credentials'
STATE = ROOT / '.local'
VENV = ROOT / '.tools'

SITES = {
    'douyin': ('douyin.com', 'iesdouyin.com'),
    'xiaohongshu': ('xiaohongshu.com', 'xhslink.com'),
    'bilibili': ('bilibili.com', 'b23.tv', 'bili2233.cn'),
    'wechat_channels': ('channels.weixin.qq.com', 'finder.video.qq.com', 'finder.weixin.qq.com'),
    'x': ('x.com', 'twitter.com', 'fxtwitter.com', 'vxtwitter.com', 't.co'),
}
HOSTS = {
    'douyin': 'https://www.douyin.com/',
    'xiaohongshu': 'https://www.xiaohongshu.com/',
    'bilibili': 'https://www.bilibili.com/',
    'wechat_channels': 'https://channels.weixin.qq.com/',
    'x': 'https://x.com/',
}
LABELS = dict(douyin='抖音', xiaohongshu='小红书', bilibili='B站', wechat_channels='视频号', x='X')
EXTRACTORS = dict(xiaohongshu='XiaoHongShu', bilibili='BiliBili', x='Twitter')
MAX_BYTES = 4 * 1024**3
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
MOBILE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1'
BAD_LINK = '请粘贴抖音、小红书、B 站、X 的单条视频分享链接，或微信视频号链接，不支持主页、图文或合集。'
BLOCKED = '该内容加密、受保护或未授权下载。请使用平台提供的保存方式。'
REDIRECT = {301, 302, 303, 307, 308}

YB_PARSE_URL = 'https://yuanbao.tencent.com/api/weixin/get_parse_result'
YB_REFERER = 'https://yuanbao.tencent.com/chat/naQivTmsDa/cf4d0079-ed1b-4c55-a3f3-2ca1379727d1'
CHANNELS_FEED_PAGE_URL = 'https%3A%2F%2Fchannels.weixin.qq.com%2Ffinder-preview%2Fpages%2Ffeed'
CHANNELS_FEED_INFO_URL = 'https://channels.weixin.qq.com/finder-preview/api/feed/get_feed_info'
MASK64 = 0xFFFFFFFFFFFFFFFF
WECHAT_CHANNELS_ENCRYPTED_PREFIX_LEN = 131072


class Problem(Exception):
    """Only these safe messages may be displayed to the user."""


def belongs(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == x or host.endswith('.' + x) for x in domains)


def validate(url: str, *, secure: bool = False, allow_custom_port: bool = False):
    try:
        if not isinstance(url, str) or len(url) > 8192 or re.search(r'[\s\\\x00-\x1f\x7f]', url):
            raise ValueError
        u = U.urlsplit(url)
        if u.scheme not in (('https',) if secure else ('http', 'https')) or u.username is not None or u.password is not None:
            raise ValueError
        h = u.hostname or ''
        default_port = 443 if u.scheme == 'https' else 80
        port_ok = (u.port in (None, default_port)) if not allow_custom_port else (u.port is None or 1 <= u.port <= 65535)
        if not re.fullmatch(r'[A-Za-z0-9.-]+', h) or '..' in h or h.endswith('.') or '.' not in h or not port_ok:
            raise ValueError
        if h.endswith(('.local', '.localhost', '.internal', '.lan')) or re.fullmatch(r'[0-9.]+', h):
            raise ValueError
        return u
    except (ValueError, UnicodeError):
        raise Problem('不支持该地址。请使用公开域名，不含用户名、密码或自定义端口。') from None


def base_url(value: str) -> str:
    value = value.strip().rstrip('/')
    if not value:
        return ''
    u = validate(value, secure=True)
    if u.query or u.fragment or u.path.endswith('/api/fetch_video_profile'):
        raise Problem('请填 HTTPS 服务根地址，不含接口名称、查询参数或密钥。')
    return value


def classify(url: str) -> str:
    u = validate(url)
    if u.hostname == 'weixin.qq.com' and re.match(r'^/sph/[^/]+', u.path):
        return 'wechat_channels'
    for platform, domains in SITES.items():
        if belongs(u.hostname, domains):
            return platform
    raise Problem(BAD_LINK)


def parse(text: str) -> tuple[str, str]:
    if not isinstance(text, str) or len(text) > 12000:
        raise Problem('分享文案太长，请只粘贴一个链接。')
    candidates = re.findall(r'''(?i)https?://[^\s<>"'，。；！、【】（）《》「」]+''', text)
    if not candidates:
        raise Problem('没有识别到链接，请从「分享 → 复制链接」粘贴完整网址。')
    found = []
    for candidate in candidates:
        url = candidate.rstrip('.,);!?]}:…')
        try:
            platform = classify(url)
        except Problem:
            continue
        found.append((platform, U.urldefrag(url).url))
    if len(found) > 1:
        raise Problem('一次只能处理一个视频，请只保留一条分享链接。')
    if not found:
        raise Problem(BAD_LINK)
    return found[0]


def parse_many(text: str, *, max_items: int = 30) -> list[dict]:
    """Extract, normalize, and deduplicate up to max_items supported video URLs across platforms."""
    if not isinstance(text, str) or len(text) > 100_000:
        raise Problem('输入文本过长，请分批粘贴链接。')
    candidates = re.findall(r'''(?i)https?://[^\s<>"'，。；！、【】（）《》「」]+''', text)
    if not candidates:
        raise Problem('没有识别到链接，请粘贴抖音、视频号、小红书、B站或 X 的视频分享链接。')

    items: list[dict] = []
    seen: set[tuple[str, str]] = set()
    first_specific_error = ''
    for candidate in candidates:
        url = U.urldefrag(candidate.rstrip('.,);!?]}:…')).url
        try:
            platform = classify(url)
            norm = normalize(platform, url)
        except Problem as exc:
            msg = str(exc)
            if not first_specific_error and '图文' in msg:
                first_specific_error = msg
            continue
        key = (platform, norm)
        if key in seen:
            continue
        seen.add(key)
        items.append({
            'platform': platform,
            'platformLabel': LABELS.get(platform, platform),
            'url': url,
            'normalized': norm,
        })

    if not items:
        raise Problem(first_specific_error or '没有识别到支持的视频链接，请粘贴抖音、小红书、B站、X 或微信视频号的单条视频链接。')
    if len(items) > max_items:
        raise Problem(f'单次批量最多支持 {max_items} 条视频链接，当前识别到 {len(items)} 条，请分批处理。')
    return items


def short(p: str, u) -> bool:
    return (
        p == 'douyin' and belongs(u.hostname, ('v.douyin.com',))
        or p == 'xiaohongshu' and belongs(u.hostname, ('xhslink.com',))
        or p == 'bilibili' and belongs(u.hostname, ('b23.tv', 'bili2233.cn'))
        or p == 'x' and belongs(u.hostname, ('t.co',))
    )


def normalize(p: str, url: str) -> str:
    u = validate(url)
    if classify(url) != p:
        raise Problem(BAD_LINK)
    if p == 'wechat_channels':
        if u.path in ('', '/') and not u.query:
            raise Problem(BAD_LINK)
        return url
    if short(p, u):
        if not u.path.strip('/'):
            raise Problem(BAD_LINK)
        return url
    info = U.parse_qs(u.query)
    if p == 'x':
        m = re.match(r'^/(?:(?:i/web|i|[A-Za-z0-9_]{1,30})/status|statuses)/([0-9]{5,25})(?:/.*)?$', u.path)
        if not m:
            raise Problem(BAD_LINK)
        return 'https://x.com/i/status/' + m.group(1)
    if p == 'douyin':
        if re.match(r'^/(?:share/)?note/\d+', u.path):
            raise Problem('这是抖音图文作品，本工具仅支持视频下载。')
        m = re.fullmatch(r'/(?:share/)?video/(\d+)/?', u.path)
        ident = m.group(1) if m else info.get('modal_id', [''])[0]
        if not re.fullmatch(r'[0-9]{5,30}', ident):
            raise Problem(BAD_LINK)
        return HOSTS[p] + 'video/' + ident
    if p == 'bilibili':
        m = re.fullmatch(r'/video/(BV[a-zA-Z0-9]{10}|av[0-9]+)/?', u.path, re.I)
        if not m:
            raise Problem(BAD_LINK)
        ident = m.group(1)
        path = 'video/' + ('BV' if ident[:2].lower() == 'bv' else 'av') + ident[2:]
    else:
        m = re.fullmatch(r'/(?:explore|discovery/item|user/profile/[^/]+)/([a-zA-Z0-9]{8,40})/?', u.path)
        if not m:
            raise Problem(BAD_LINK)
        path = 'explore/' + m.group(1)
    return HOSTS[p] + path + ('?' + u.query if u.query else '')


def public_ip(host: str, port: int):
    try:
        ips = [ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    except (OSError, ValueError):
        raise Problem('域名解析失败，请检查网络和服务地址后重试。') from None
    if not ips or not all(ip.is_global and not ip.is_multicast for ip in ips):
        raise Problem('目标解析到本地或保留地址，已停止。请检查链接及 DNS 设置。')
    return sorted(ips, key=lambda x: x.version)


def system_http_proxy() -> str:
    """Return local HTTP proxy (e.g. http://127.0.0.1:7897) from OS/env if valid."""
    try:
        proxies = urllib.request.getproxies() or {}
    except Exception:
        return ''
    for key in ('https', 'http'):
        raw = str(proxies.get(key) or '').strip()
        if not raw:
            continue
        candidate = raw if '://' in raw else 'http://' + raw
        try:
            pu = U.urlsplit(candidate)
            if pu.scheme in ('http', 'https') and pu.hostname in ('127.0.0.1', 'localhost') and pu.port and 1 <= pu.port <= 65535:
                return f'http://{pu.hostname}:{pu.port}'
        except (ValueError, UnicodeError):
            continue
    return ''


@contextlib.contextmanager
def request(
    url: str,
    *,
    method: str = 'GET',
    headers: dict | None = None,
    data: bytes | None = None,
    allow_custom_port: bool = False,
    use_proxy: bool = False,
    timeout: int = 25,
):
    """Resolve once, dial vetted public IP (or local OS proxy when use_proxy=True), keep verified TLS hostname. No automatic redirects."""
    u = validate(url, allow_custom_port=allow_custom_port)
    port = u.port or (443 if u.scheme == 'https' else 80)
    route = U.quote(u.path or '/', safe="/%:+-._~!$&'()*,;=@")
    if u.query:
        route += '?' + U.quote(u.query, safe="/%:+-._~!$&'()*,;=@?[]")

    proxy_url = system_http_proxy() if use_proxy else ''
    if proxy_url:
        pu = U.urlsplit(proxy_url)
        if u.scheme == 'https':
            client = http.client.HTTPSConnection(pu.hostname, pu.port, timeout=timeout)
            client.set_tunnel(u.hostname, port)
            req_target = route
        else:
            client = http.client.HTTPConnection(pu.hostname, pu.port, timeout=timeout)
            host_part = u.hostname if port == 80 else f'{u.hostname}:{port}'
            req_target = f'http://{host_part}{route}'
    else:
        addr = public_ip(u.hostname, port)
        client = (http.client.HTTPSConnection if u.scheme == 'https' else http.client.HTTPConnection)(u.hostname, port, timeout=timeout)

        def connect(_address, conn_timeout, source_address):
            last = None
            for ip in addr[:3]:
                try:
                    return socket.create_connection((str(ip), port), conn_timeout, source_address)
                except OSError as exc:
                    last = exc
            raise last  # type: ignore[misc]

        client._create_connection = connect
        req_target = route

    try:
        client.request(method, req_target, body=data, headers={'User-Agent': UA, 'Accept-Encoding': 'identity', **(headers or {})})
        with client.getresponse() as response:
            yield response
    finally:
        client.close()


def expand(platform: str, url: str) -> str:
    original = validate(url)
    for _ in range(6):
        if classify(url) != platform:
            raise Problem('短链跳转到了其他网站，请粘贴原平台的作品链接。')
        try:
            normalized = normalize(platform, url)
            if not short(platform, validate(url)):
                return normalized
        except Problem as exc:
            if '图文作品' in str(exc):
                raise
            if not short(platform, original):
                raise
        hdrs = {'Referer': HOSTS[platform]} if platform == 'xiaohongshu' else {}
        if platform == 'douyin':
            hdrs['User-Agent'] = MOBILE_UA
        with request(url, headers=hdrs, use_proxy=(platform == 'x')) as res:
            location = res.getheader('Location')
            if res.status not in REDIRECT or not location:
                raise Problem('短链接未能展开。请在浏览器打开，复制地址栏里完整的作品链接。')
            url = U.urldefrag(U.urljoin(url, location)).url
    raise Problem('短链接跳转过多，请换成完整作品链接。')


def media_url(url: str, *, allow_encrypted: bool = False) -> str:
    u = validate(url, allow_custom_port=True)
    blocked_keys = {'drm', 'has_drm'}
    if not allow_encrypted:
        blocked_keys |= {'encfilekey', 'decrypt_key', 'decryptkey', 'decodekey', 'video_decrypt_key'}
    if any(k.lower() in blocked_keys for k in U.parse_qs(u.query, keep_blank_values=True)):
        raise Problem(BLOCKED)
    return url


def safe_filename(platform: str, title: str, suffix: str = '.mp4') -> str:
    """Build a safe Windows filename like 抖音_视频标题_20261214_180000.mp4."""
    prefix = LABELS.get(platform, platform)
    cleaned = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]+', ' ', str(title or ''))
    cleaned = re.sub(r'\s+', ' ', cleaned).strip().strip('. ')
    if len(cleaned) > 36:
        cleaned = cleaned[:36].rstrip(' ._')
    stamp = time.strftime('%Y%m%d_%H%M%S')
    if cleaned:
        return f'{prefix}_{cleaned}_{stamp}{suffix}'
    return f'{prefix}_{stamp}_{secrets.token_hex(3)}{suffix}'


def _extract_decrypt_key_from_url(video_url: str) -> str | None:
    query = U.parse_qs(U.urlsplit(video_url or '').query)
    key = (query.get('encfilekey') or [''])[0].strip()
    if not key:
        return None
    candidate = key[2:].lower() if key.lower().startswith('0x') else key.lower()
    if candidate.isdigit() or (candidate and all(ch in '0123456789abcdef' for ch in candidate)):
        return key
    return None


def _pick_first_url(value) -> str:
    if isinstance(value, str) and value.startswith(('https://', 'http://')):
        return value
    if isinstance(value, dict):
        for k in ('url', 'download_url', 'play_url', 'src', 'mp4_url', 'videoUrl', 'originVideoUrl'):
            u = value.get(k)
            if isinstance(u, str) and u.startswith(('https://', 'http://')):
                return u
        for k in ('url_list', 'urls'):
            arr = value.get(k)
            if isinstance(arr, list):
                for item in arr:
                    found = _pick_first_url(item)
                    if found:
                        return found
    if isinstance(value, list):
        for item in value:
            found = _pick_first_url(item)
            if found:
                return found
    return ''


def _read_json_response(res, label: str, max_bytes: int = 2_000_000) -> dict:
    body = res.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise Problem(f'{label}返回内容过大，已停止解析。')
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise Problem(f'{label}未返回有效的 JSON 数据。') from None
    if not isinstance(data, dict):
        raise Problem(f'{label}返回数据结构异常。')
    return data


def _parse_duration_seconds(value) -> int:
    try:
        num = float(value or 0)
    except (TypeError, ValueError):
        return 0
    if num <= 0:
        return 0
    if num > 3600:
        num = num / 1000.0
    return int(round(num))


def channels_via_yuanbao(share_url: str, cookie: str) -> dict:
    """Resolve WeChat Channels video metadata and stream options via Tencent Yuanbao."""
    if not cookie.strip():
        raise Problem('未配置腾讯元宝登录信息。')
    yb_headers = {
        'accept': 'application/json, text/plain, */*',
        'accept-language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'content-type': 'application/json',
        'origin': 'https://yuanbao.tencent.com',
        'referer': YB_REFERER,
        'user-agent': UA,
        'x-language': 'zh-CN',
        'x-platform': 'windows',
        'x-requested-with': 'XMLHttpRequest',
        'x-source': 'web',
        'x-web-third-source': 'main',
        'x-webdriver': '0',
        'cookie': cookie.strip(),
    }
    payload = json.dumps({'type': 'video_channel_url', 'url': share_url, 'scene': 1}, ensure_ascii=False).encode('utf-8')
    with request(YB_PARSE_URL, method='POST', headers=yb_headers, data=payload) as res:
        if res.status in (401, 403):
            raise Problem('腾讯元宝登录已失效，请在「账号与登录」重新扫码登录元宝。')
        if not (200 <= res.status < 300):
            raise Problem(f'元宝解析接口返回 HTTP {res.status}，请重新登录元宝或稍后重试。')
        parse_data = _read_json_response(res, '元宝解析接口')

    if parse_data.get('code') not in (0, None):
        raise Problem(f"元宝解析失败：{parse_data.get('msg') or parse_data.get('code')}")

    data_block = parse_data.get('data') or {}
    playable_url = data_block.get('playable_url') or ''
    if not playable_url:
        raise Problem('元宝未返回视频号播放参数，可能登录已过期或该视频不支持。')

    query = U.parse_qs(U.urlsplit(playable_url).query)
    general_token = (query.get('token') or [''])[0].strip()
    export_id = (query.get('eid') or [''])[0].strip()
    if not general_token or not export_id:
        raise Problem('元宝解析结果缺少视频参数。')

    rid = f'{int(time.time()):x}-{secrets.token_hex(4)}'
    endpoint = f'{CHANNELS_FEED_INFO_URL}?_rid={rid}&_pageUrl={CHANNELS_FEED_PAGE_URL}'
    feed_referer = (
        'https://channels.weixin.qq.com/finder-preview/pages/feed'
        f'?entry_card_type=48&comment_scene=39&appid=0&token={general_token}&entry_scene=0&eid={export_id}'
    )
    feed_headers = {
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'Content-Type': 'application/json',
        'Origin': 'https://channels.weixin.qq.com',
        'Referer': feed_referer,
        'User-Agent': UA,
    }
    feed_body = json.dumps({'baseReq': {'generalToken': general_token}, 'exportId': export_id}, ensure_ascii=False).encode('utf-8')
    with request(endpoint, method='POST', headers=feed_headers, data=feed_body) as res:
        if not (200 <= res.status < 300):
            raise Problem(f'视频号详情接口返回 HTTP {res.status}，请稍后重试。')
        feed_data = _read_json_response(res, '视频号详情接口')

    if feed_data.get('errCode') not in (0, None):
        raise Problem(f"视频号详情获取失败：{feed_data.get('errMsg') or feed_data.get('errCode')}")

    inner = feed_data.get('data') or {}
    feed_info = inner.get('feedInfo') if isinstance(inner, dict) else None
    author_info = inner.get('authorInfo') if isinstance(inner, dict) else None
    if not isinstance(feed_info, dict):
        raise Problem('视频号详情接口未返回视频信息。')

    candidates_spec = [
        ('原画高清', 'H.264', '原画直出', feed_info.get('originVideoUrl')),
        ('标准画质', 'H.264', '通用兼容', feed_info.get('videoUrl')),
        ('H.264 清晰', 'H.264', '通用兼容', _pick_first_url(feed_info.get('h264VideoInfo'))),
        ('H.265 高清', 'H.265', '超清省流', _pick_first_url(feed_info.get('h265VideoInfo'))),
    ]
    streams: list[dict] = []
    seen_urls: set[str] = set()
    for label, codec, hint, raw in candidates_spec:
        if isinstance(raw, str) and raw.startswith(('https://', 'http://')) and raw not in seen_urls:
            seen_urls.add(raw)
            safe_url = media_url(raw, allow_encrypted=True)
            streams.append({
                'label': label,
                'codec': codec,
                'hint': hint,
                'url': safe_url,
                'decrypt_key': _extract_decrypt_key_from_url(safe_url),
            })

    if not streams:
        raise Problem('视频号详情中未找到可下载的视频直链。')

    title = (feed_info.get('description') or data_block.get('desc') or '').strip()
    author = ''
    if isinstance(author_info, dict):
        author = str(author_info.get('nickname') or '').strip()
    if not author:
        author = str(data_block.get('author') or '').strip()
    cover_url = str(feed_info.get('coverUrl') or data_block.get('cover_url') or '').strip()
    duration = _parse_duration_seconds(feed_info.get('duration') or feed_info.get('videoDuration'))

    return {
        'urls': [s['url'] for s in streams],
        'streams': streams,
        'title': title,
        'author': author,
        'cover_url': cover_url,
        'duration': duration,
        'decrypt_key': streams[0]['decrypt_key'],
    }


def channel_media(data: dict) -> dict:
    """Extract downloadable media URLs, metadata, and optional decrypt key from adapter payload."""
    queue = [(data, False)]
    files = []
    decrypt_key = None
    title = ''
    author = ''
    cover_url = ''
    duration = 0
    while queue:
        node, is_media = queue.pop(0)
        if len(queue) > 160:
            raise Problem('视频号服务返回的数据结构过于复杂。')
        if isinstance(node, list):
            queue.extend((x, is_media) for x in node[:12])
            continue
        if not isinstance(node, dict):
            continue
        for key in ('drm', 'has_drm'):
            if node.get(key) not in (None, False, 0, '0', '', 'false'):
                raise Problem(BLOCKED)
        if node.get('can_download') is False or node.get('download_allowed') is False:
            raise Problem(BLOCKED)
        if not title:
            for tk in ('title', 'desc', 'description'):
                tv = node.get(tk)
                if isinstance(tv, str) and tv.strip():
                    title = tv.strip()
                    break
        if not author:
            for ak in ('author_name', 'nickname', 'nick_name', 'finder_nickname'):
                av = node.get(ak)
                if isinstance(av, str) and av.strip():
                    author = av.strip()
                    break
        if not cover_url:
            for ck in ('cover_url', 'coverUrl', 'cover', 'thumb_url', 'poster'):
                cv = _pick_first_url(node.get(ck))
                if cv:
                    cover_url = cv
                    break
        if not duration:
            duration = _parse_duration_seconds(node.get('duration') or node.get('video_duration'))
        if decrypt_key in (None, '', 0, '0'):
            for dk in ('decrypt_key', 'video_decrypt_key', 'enc_key', 'decodeKey'):
                dv = node.get(dk)
                if dv not in (None, '', 0, '0', False):
                    decrypt_key = dv
                    break
        for key in ('data', 'result', 'profile', 'feed', 'item', 'object', 'video', 'media', 'resource', 'play_info', 'download_info', 'author', 'creator'):
            if key in node:
                queue.append((node[key], is_media or key in ('video', 'media', 'resource', 'play_info', 'download_info')))
        for key in ('download_url', 'video_url', 'play_url', 'mp4_url', 'videoUrl', 'originVideoUrl') + (('url', 'src') if is_media else ()):
            value = node.get(key)
            if isinstance(value, str) and value.startswith(('https://', 'http://')) and value not in files:
                files.append(value)
            elif isinstance(value, (dict, list)):
                queue.append((value, True))
    if not files:
        raise Problem('视频号服务没有返回可直接保存的视频。请核对链接权限和接口返回字段。')
    streams = []
    for idx, raw in enumerate(files[:4]):
        safe_u = media_url(raw, allow_encrypted=True)
        dk = decrypt_key if idx == 0 else (_extract_decrypt_key_from_url(safe_u) or decrypt_key)
        streams.append({
            'label': '原画高清' if idx == 0 else f'备用流 {idx + 1}',
            'codec': 'MP4',
            'hint': '标准格式',
            'url': safe_u,
            'decrypt_key': dk,
        })
    return {
        'urls': [s['url'] for s in streams],
        'streams': streams,
        'title': title,
        'author': author,
        'cover_url': cover_url,
        'duration': duration,
        'decrypt_key': streams[0]['decrypt_key'],
    }


def channels(url: str, base: str, token: str) -> dict:
    """Resolve WeChat Channels via third-party HTTPS adapter (/api/fetch_video_profile)."""
    if not base:
        raise Problem('视频号需先在「账号与登录」扫码登录腾讯元宝，或在高级选项中配置解析服务。')
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    payload = json.dumps({'url': url}, ensure_ascii=False).encode('utf-8')
    with request(base_url(base) + '/api/fetch_video_profile', method='POST', headers=headers, data=payload) as r:
        if r.status in (401, 403):
            raise Problem('视频号服务拒绝请求，请检查 Token、接口权限及分享链接。')
        if r.status in REDIRECT:
            raise Problem('为保护 Token，已拒绝服务跳转。请配置最终 HTTPS 根地址。')
        if r.status != 200:
            raise Problem('视频号接口返回 HTTP %d，请检查服务和配额。' % r.status)
        data = _read_json_response(r, '视频号解析服务')
    return channel_media(data)


def x_via_fxtwitter(status_url: str) -> dict:
    """Resolve X (Twitter) public video tweet metadata and MP4 variants via api.fxtwitter.com."""
    normalized = normalize('x', status_url)
    tid = normalized.rsplit('/', 1)[-1]
    endpoint = f'https://api.fxtwitter.com/i/status/{tid}'
    headers = {'Accept': 'application/json', 'User-Agent': UA}
    with request(endpoint, headers=headers, use_proxy=True, timeout=20) as res:
        if res.status == 404:
            raise Problem('这条 X 推文不存在或已被删除。')
        if not (200 <= res.status < 300):
            raise Problem(f'X 备用解析接口返回 HTTP {res.status}，请稍后重试或确认代理连接正常。')
        data = _read_json_response(res, 'X 备用解析接口')

    tweet = data.get('tweet') or {}
    if not isinstance(tweet, dict):
        raise Problem('未从 X 响应中读取到推文信息。')
    media_block = tweet.get('media') or {}
    videos = media_block.get('videos') or []
    if not isinstance(videos, list) or not videos:
        raise Problem('这条 X 推文不包含可下载的视频。')

    v0 = videos[0] if isinstance(videos[0], dict) else {}
    raw_variants = v0.get('variants') or []
    if not raw_variants and v0.get('url'):
        raw_variants = [{'url': v0.get('url'), 'content_type': 'video/mp4', 'bitrate': 0}]

    fallback_w = int(v0.get('width') or 0)
    fallback_h = int(v0.get('height') or 0)
    streams: list[dict] = []
    seen: set[str] = set()
    for item in raw_variants:
        if not isinstance(item, dict):
            continue
        ctype = str(item.get('content_type') or '').lower()
        raw_u = str(item.get('url') or '').strip()
        if not raw_u.startswith(('https://', 'http://')) or raw_u in seen:
            continue
        if ctype and ctype != 'video/mp4':
            continue
        if not ctype and '.mp4' not in raw_u.lower():
            continue
        seen.add(raw_u)
        m = re.search(r'/vid/(?:avc1/)?(\d+)x(\d+)/', raw_u)
        w = int(m.group(1)) if m else fallback_w
        h = int(m.group(2)) if m else fallback_h
        bitrate = int(item.get('bitrate') or 0)
        streams.append({'url': media_url(raw_u), 'width': w, 'height': h, 'bitrate': bitrate})

    if not streams:
        raise Problem('未在这条 X 推文中找到可直接下载的 MP4 视频流。')

    author_obj = tweet.get('author') or {}
    author = str(author_obj.get('name') or author_obj.get('screen_name') or '').strip() if isinstance(author_obj, dict) else ''
    text = str(tweet.get('text') or '').strip()
    cover_url = str(v0.get('thumbnail_url') or '').strip()
    duration = int(round(float(v0.get('duration') or 0)))

    return {
        'title': text[:80].replace('\n', ' ').strip() if text else f'X视频_{tid}',
        'description': text,
        'author': author,
        'cover_url': cover_url,
        'duration': duration,
        'streams': streams,
    }


def _u64(value: int) -> int:
    return value & MASK64


def _mix(a: int, b: int, c: int, d: int, e: int, f: int, g: int, h: int):
    a = _u64(a - e); f = _u64(f ^ (h >> 9)); h = _u64(h + a)
    b = _u64(b - f); g = _u64(g ^ _u64(a << 9)); a = _u64(a + b)
    c = _u64(c - g); h = _u64(h ^ (b >> 23)); b = _u64(b + c)
    d = _u64(d - h); a = _u64(a ^ _u64(c << 15)); c = _u64(c + d)
    e = _u64(e - a); b = _u64(b ^ (d >> 14)); d = _u64(d + e)
    f = _u64(f - b); c = _u64(c ^ _u64(e << 20)); e = _u64(e + f)
    g = _u64(g - c); d = _u64(d ^ (f >> 17)); f = _u64(f + g)
    h = _u64(h - d); e = _u64(e ^ _u64(g << 14)); g = _u64(g + h)
    return a, b, c, d, e, f, g, h


class _Isaac64:
    """ISAAC64 PRNG used by WeChat Channels encrypted prefix stream."""

    def __init__(self, enc_key: int):
        self.randcnt = 255
        self.seed = [0] * 256
        self.mm = [0] * 256
        self.aa = 0
        self.bb = 0
        self.cc = 0
        self.seed[0] = _u64(enc_key)
        self._init()

    def _init(self) -> None:
        golden = 0x9E3779B97F4A7C13
        a = b = c = d = e = f = g = h = golden
        for _ in range(4):
            a, b, c, d, e, f, g, h = _mix(a, b, c, d, e, f, g, h)
        for i in range(0, 256, 8):
            a = _u64(a + self.seed[i]); b = _u64(b + self.seed[i + 1])
            c = _u64(c + self.seed[i + 2]); d = _u64(d + self.seed[i + 3])
            e = _u64(e + self.seed[i + 4]); f = _u64(f + self.seed[i + 5])
            g = _u64(g + self.seed[i + 6]); h = _u64(h + self.seed[i + 7])
            a, b, c, d, e, f, g, h = _mix(a, b, c, d, e, f, g, h)
            self.mm[i:i + 8] = [a, b, c, d, e, f, g, h]
        for i in range(0, 256, 8):
            a = _u64(a + self.mm[i]); b = _u64(b + self.mm[i + 1])
            c = _u64(c + self.mm[i + 2]); d = _u64(d + self.mm[i + 3])
            e = _u64(e + self.mm[i + 4]); f = _u64(f + self.mm[i + 5])
            g = _u64(g + self.mm[i + 6]); h = _u64(h + self.mm[i + 7])
            a, b, c, d, e, f, g, h = _mix(a, b, c, d, e, f, g, h)
            self.mm[i:i + 8] = [a, b, c, d, e, f, g, h]
        self._isaac64()

    def _isaac64(self) -> None:
        self.cc = _u64(self.cc + 1)
        self.bb = _u64(self.bb + self.cc)
        for i in range(256):
            if i % 4 == 0:
                self.aa = _u64(~(self.aa ^ _u64(self.aa << 21)))
            elif i % 4 == 1:
                self.aa = _u64(self.aa ^ (self.aa >> 5))
            elif i % 4 == 2:
                self.aa = _u64(self.aa ^ _u64(self.aa << 12))
            else:
                self.aa = _u64(self.aa ^ (self.aa >> 33))
            self.aa = _u64(self.aa + self.mm[(i + 128) % 256])
            x = self.mm[i]
            y = _u64(self.mm[(x >> 3) % 256] + self.aa + self.bb)
            self.mm[i] = y
            self.bb = _u64(self.mm[(y >> 11) % 256] + x)
            self.seed[i] = self.bb

    def next_u64(self) -> int:
        result = self.seed[self.randcnt]
        if self.randcnt == 0:
            self._isaac64()
            self.randcnt = 255
        else:
            self.randcnt -= 1
        return result


def decrypt_wechat_channels_file(filepath: str | Path, decrypt_key) -> None:
    """In-place ISAAC64 XOR decryption for the encrypted prefix of WeChat Channels videos."""
    if decrypt_key in (None, '', 0, '0'):
        return
    key_text = str(decrypt_key).strip().lower()
    numeric_candidate = key_text[2:] if key_text.startswith('0x') else key_text
    if not numeric_candidate:
        return
    if not numeric_candidate.isdigit() and not all(ch in '0123456789abcdef' for ch in numeric_candidate):
        return
    try:
        key_value = int(key_text, 10)
    except ValueError:
        key_value = int(numeric_candidate, 16)

    path = Path(filepath)
    data = bytearray(path.read_bytes())
    enc_len = min(len(data), WECHAT_CHANNELS_ENCRYPTED_PREFIX_LEN)
    if enc_len <= 0:
        return
    isaac = _Isaac64(key_value)
    for start in range(0, enc_len, 8):
        random_bytes = isaac.next_u64().to_bytes(8, 'big')
        for offset in range(8):
            index = start + offset
            if index >= enc_len:
                break
            data[index] ^= random_bytes[offset]
    path.write_bytes(data)
