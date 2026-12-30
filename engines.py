"""Tool discovery/installation (China mirror friendly) and 4-platform multi-quality video inspector."""
from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import credentials as creds
from sources import (
    BAD_LINK,
    BLOCKED,
    EXTRACTORS,
    HOSTS,
    LABELS,
    ROOT,
    SITES,
    STATE,
    UA,
    VENV,
    Problem,
    belongs,
    channels,
    channels_via_yuanbao,
    expand,
    media_url,
    public_ip,
    system_http_proxy,
    validate,
    x_via_fxtwitter,
)


@dataclass
class QualityOption:
    id: str
    label: str
    resolution: str
    codec: str
    codec_hint: str
    size_bytes: int
    recommended: bool
    video_candidates: list[str]
    audio_candidates: list[str] = field(default_factory=list)
    decrypt_key: str | int | None = None

    def to_public_dict(self) -> dict:
        return {
            'id': self.id,
            'label': self.label,
            'resolution': self.resolution,
            'codec': self.codec,
            'codecHint': self.codec_hint,
            'sizeBytes': self.size_bytes,
            'recommended': self.recommended,
        }


@dataclass
class InspectedVideo:
    inspect_id: str
    platform: str
    source_url: str
    title: str
    author: str
    cover_url: str
    duration: int
    referer: str
    headers: dict[str, str]
    qualities: list[QualityOption]
    default_quality_id: str
    cover_candidates: list[str] = field(default_factory=list)
    description: str = ''
    subtitle_candidates: list[dict] = field(default_factory=list)
    audio_only_candidates: list[str] = field(default_factory=list)

    def to_public_dict(self) -> dict:
        return {
            'inspectId': self.inspect_id,
            'platform': self.platform,
            'platformLabel': LABELS.get(self.platform, self.platform),
            'title': self.title or '未命名视频',
            'description': self.description,
            'author': self.author,
            'hasCover': bool(self.cover_url or self.cover_candidates),
            'hasNativeSubtitle': bool(self.subtitle_candidates),
            'duration': self.duration,
            'defaultQualityId': self.default_quality_id,
            'qualities': [q.to_public_dict() for q in self.qualities],
        }


@dataclass
class ResolvedMedia:
    platform: str
    title: str
    video_candidates: list[str]
    audio_candidates: list[str] = field(default_factory=list)
    referer: str = ''
    headers: dict[str, str] = field(default_factory=dict)
    decrypt_key: str | int | None = None


def media_for_quality(inspected: InspectedVideo, quality_id: str = '') -> ResolvedMedia:
    chosen = None
    if quality_id:
        chosen = next((q for q in inspected.qualities if q.id == quality_id), None)
    if chosen is None:
        chosen = next((q for q in inspected.qualities if q.id == inspected.default_quality_id), None)
    if chosen is None and inspected.qualities:
        chosen = inspected.qualities[0]
    if chosen is None:
        raise Problem('未找到可用的清晰度档位。')
    return ResolvedMedia(
        platform=inspected.platform,
        title=inspected.title,
        video_candidates=list(chosen.video_candidates),
        audio_candidates=list(chosen.audio_candidates),
        referer=inspected.referer,
        headers=dict(inspected.headers),
        decrypt_key=chosen.decrypt_key,
    )


def ffmpeg() -> str:
    """Find FFmpeg binary from PATH, local folder, .tools, or imageio-ffmpeg."""
    binary = shutil.which('ffmpeg')
    if binary:
        return binary
    for candidate in (ROOT / 'ffmpeg.exe', VENV / 'ffmpeg.exe'):
        if candidate.is_file():
            return str(candidate)
    try:
        import imageio_ffmpeg
        binary = imageio_ffmpeg.get_ffmpeg_exe()
        if binary and (Path(binary).is_file() or shutil.which(binary)):
            return binary
    except (ImportError, RuntimeError, OSError):
        pass
    return ''


def find_browser() -> tuple[str, str]:
    """Locate Chrome, Edge, or Playwright Chromium executable. Returns (path, label)."""
    if os.name == 'nt':
        for env_key in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
            base = os.environ.get(env_key)
            if base:
                path = Path(base) / 'Google/Chrome/Application/chrome.exe'
                if path.is_file():
                    return str(path), 'Google Chrome'
        for env_key in ('ProgramFiles(x86)', 'ProgramFiles', 'LOCALAPPDATA'):
            base = os.environ.get(env_key)
            if base:
                path = Path(base) / 'Microsoft/Edge/Application/msedge.exe'
                if path.is_file():
                    return str(path), 'Microsoft Edge'
        pw_roots = [VENV / 'ms-playwright']
        if os.environ.get('LOCALAPPDATA'):
            pw_roots.append(Path(os.environ['LOCALAPPDATA']) / 'ms-playwright')
        for pw_root in pw_roots:
            if pw_root.is_dir():
                for candidate in sorted(pw_root.glob('chromium-*/chrome-win*/chrome.exe'), reverse=True):
                    if candidate.is_file():
                        return str(candidate), 'Playwright Chromium'
        return '', ''
    for name, label in (('google-chrome', 'Google Chrome'), ('chromium', 'Chromium'), ('microsoft-edge', 'Microsoft Edge')):
        found = shutil.which(name)
        if found:
            return found, label
    return '', ''


def guest_browser() -> str:
    return find_browser()[0]


def deps() -> dict:
    """Inspect local Python dependencies, FFmpeg, and browser availability."""
    yt_ver = ''
    try:
        from yt_dlp.version import __version__
        yt_ver = __version__
    except (ImportError, OSError):
        pass
    ff_path = ffmpeg()
    pw_ok = bool(importlib.util.find_spec('playwright'))
    browser_path, browser_name = find_browser()
    missing = []
    if not ff_path:
        missing.append('FFmpeg 视频合并工具')
    if not yt_ver:
        missing.append('yt-dlp 解析组件')
    if not pw_ok:
        missing.append('Playwright 浏览器引擎')
    if not browser_path:
        missing.append('Chrome / Edge / 内置浏览器')
    return {
        'python': sys.version.split()[0],
        'ffmpeg': bool(ff_path),
        'ffmpegPath': ff_path,
        'ytDlp': yt_ver,
        'playwright': pw_ok,
        'browser': bool(browser_path),
        'browserName': browser_name,
        'chrome': bool(browser_path),
        'ready': not missing,
        'missing': missing,
    }


def install_missing_tools(progress_cb) -> dict:
    """Install the 3 required video-download packages into .tools via China mirrors first."""
    req_file = ROOT / 'requirements.txt'
    if not req_file.is_file():
        raise Problem('缺少 requirements.txt，无法自动安装依赖。')
    VENV.mkdir(parents=True, exist_ok=True)
    if str(VENV) not in sys.path:
        sys.path.insert(0, str(VENV))

    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    mirrors = [
        ('阿里云国内镜像', ['-i', 'https://mirrors.aliyun.com/pypi/simple/', '--trusted-host', 'mirrors.aliyun.com']),
        ('腾讯云国内镜像', ['-i', 'https://mirrors.cloud.tencent.com/pypi/simple', '--trusted-host', 'mirrors.cloud.tencent.com']),
        ('清华国内镜像', ['-i', 'https://pypi.tuna.tsinghua.edu.cn/simple', '--trusted-host', 'pypi.tuna.tsinghua.edu.cn']),
        ('官方源', []),
    ]
    progress_cb(12, '正在准备安装 3 个必要视频组件（约 70 MB 下载量，无需代理）…')
    last_err = ''
    installed = False
    for idx, (label, extra_args) in enumerate(mirrors):
        progress_cb(18 + idx * 15, f'正在通过{label}下载并安装必要组件，请稍候…')
        cmd = [
            sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
            '--upgrade', '--target', str(VENV), '-r', str(req_file), *extra_args,
        ]
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding='utf-8', errors='replace', timeout=420, creationflags=creationflags,
        )
        if proc.returncode == 0:
            installed = True
            break
        lines = [line.strip() for line in (proc.stdout or '').splitlines() if line.strip()]
        last_err = lines[-1] if lines else f'退出码 {proc.returncode}'

    if not installed:
        raise Problem(f'自动安装失败（{last_err}）。请检查网络连接后重试。')

    importlib.invalidate_caches()
    if str(VENV) not in sys.path:
        sys.path.insert(0, str(VENV))

    browser_path, _ = find_browser()
    if not browser_path and importlib.util.find_spec('playwright'):
        progress_cb(80, '未检测到本机 Edge/Chrome，正在补充安装内置 Chromium 浏览器…')
        env = dict(os.environ)
        env['PLAYWRIGHT_BROWSERS_PATH'] = str(VENV / 'ms-playwright')
        env['PLAYWRIGHT_DOWNLOAD_HOST'] = 'https://npmmirror.com/mirrors/playwright'
        env['PYTHONPATH'] = str(VENV) + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
        proc = subprocess.run(
            [sys.executable, '-m', 'playwright', 'install', 'chromium'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding='utf-8', errors='replace', timeout=420, env=env, creationflags=creationflags,
        )
        if proc.returncode != 0:
            raise Problem('核心组件已安装，但未检测到 Edge/Chrome 且内置浏览器下载失败，建议安装 Microsoft Edge 或 Chrome 后重启。')

    progress_cb(95, '正在复检已安装的工具…')
    return deps()


class Quiet:
    def debug(self, *a, **kw): pass
    info = warning = error = debug


def _resolution_label(width: int, height: int, fps: float | int = 0) -> tuple[str, str]:
    short_side = min(width, height) if (width and height) else (height or width or 0)
    res = f'{width}x{height}' if (width and height) else (f'{short_side}p' if short_side else '')
    if short_side >= 2000:
        name = '4K 超清'
    elif short_side >= 1350:
        name = '2K 超清'
    elif short_side >= 1000:
        name = '1080P 超清' if fps and fps >= 50 else '1080P 高清'
    elif short_side >= 700:
        name = '720P 高清'
    elif short_side >= 500:
        name = '540P 清晰'
    elif short_side >= 420:
        name = '480P 清晰'
    elif short_side > 0:
        name = f'{short_side}P 流畅'
    else:
        name = '原画'
    if fps and fps >= 50 and '帧' not in name and short_side >= 1000:
        name = name.replace('超清', '60帧').replace('高清', '60帧')
    return name, res


def _codec_family(raw_codec: str) -> tuple[str, str]:
    c = (raw_codec or '').lower()
    if c.startswith(('avc', 'h264', 'h.264')):
        return 'H.264', '通用兼容'
    if c.startswith(('hev', 'hvc', 'h265', 'h.265')):
        return 'H.265', '超清省流'
    if c.startswith('av01') or 'av1' in c:
        return 'AV1', '高压缩比'
    if c:
        return raw_codec.upper()[:8], '视频流'
    return 'MP4', '通用兼容'


def _estimate_size(fmt: dict, duration: int) -> int:
    for key in ('filesize', 'filesize_approx'):
        val = fmt.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    tbr = fmt.get('tbr') or fmt.get('vbr') or 0
    if tbr and duration:
        return int(float(tbr) * 1000 / 8 * duration)
    return 0


def _pick_ytdlp_qualities(data: dict, platform: str) -> tuple[list[QualityOption], str, str, str, str, int]:
    if not isinstance(data, dict) or data.get('_type', 'video') not in ('video', None):
        raise Problem(BAD_LINK)
    if data.get('has_drm') or data.get('availability') in ('premium_only', 'subscriber_only', 'private', 'needs_auth') or data.get('is_live'):
        raise Problem(BLOCKED)

    items = []
    for f in data.get('formats') or [data]:
        if not isinstance(f, dict) or f.get('has_drm') or f.get('fragments'):
            continue
        if f.get('protocol') not in ('http', 'https', None) or not str(f.get('url', '')).startswith(('https://', 'http://')):
            continue
        if f.get('ext') in ('m3u8', 'html', 'mhtml', 'jpg', 'png', 'gif'):
            continue
        items.append(f)

    videos = [x for x in items if x.get('vcodec') != 'none']
    if not videos:
        raise Problem('未找到可直接保存的普通视频，可能是图文、付费内容或需要登录后观看。')

    duration = int(round(float(data.get('duration') or 0)))
    audios = [x for x in items if x.get('vcodec') == 'none' and x.get('acodec') != 'none']
    m4a_audios = [x for x in audios if x.get('ext') == 'm4a']
    best_audio_list: list[str] = []
    audio_size = 0
    if audios:
        chosen_audio = (m4a_audios or audios)[-1]
        best_audio_list.append(media_url(chosen_audio['url']))
        audio_size = _estimate_size(chosen_audio, duration)
        for a in reversed(audios):
            u = a.get('url')
            if u and u not in best_audio_list:
                best_audio_list.append(media_url(u))
            if len(best_audio_list) >= 3:
                break

    # Group by (short_side, codec_family) and keep highest bitrate per group.
    grouped: dict[tuple[int, str], list[dict]] = {}
    for f in videos:
        if f.get('acodec') == 'none' and not best_audio_list:
            continue
        w = int(f.get('width') or 0)
        h = int(f.get('height') or 0)
        short_side = min(w, h) if (w and h) else (h or w or 0)
        codec_name, _ = _codec_family(str(f.get('vcodec') or ''))
        grouped.setdefault((short_side, codec_name), []).append(f)

    if not grouped:
        raise Problem('该视频仅提供分离视频轨且缺少音频流，请尝试在「账号与登录」中扫码登录 B 站后再试。')

    options: list[QualityOption] = []
    for idx, ((short_side, codec_name), group) in enumerate(
        sorted(grouped.items(), key=lambda kv: (kv[0][0], 1 if kv[0][1] == 'H.264' else 0), reverse=True)
    ):
        group.sort(key=lambda x: float(x.get('tbr') or x.get('vbr') or x.get('filesize') or 0), reverse=True)
        top = group[0]
        w = int(top.get('width') or 0)
        h = int(top.get('height') or 0)
        fps = float(top.get('fps') or 0)
        label, res = _resolution_label(w, h, fps)
        _, hint = _codec_family(str(top.get('vcodec') or ''))
        v_urls = []
        for g in group:
            u = g.get('url')
            if u and u not in v_urls:
                v_urls.append(media_url(u))
            if len(v_urls) >= 3:
                break
        needs_audio = top.get('acodec') == 'none'
        a_urls = best_audio_list if needs_audio else []
        est = _estimate_size(top, duration) + (audio_size if needs_audio else 0)
        options.append(QualityOption(
            id=f'q{idx + 1}',
            label=label,
            resolution=res,
            codec=codec_name,
            codec_hint=hint,
            size_bytes=est,
            recommended=False,
            video_candidates=v_urls,
            audio_candidates=a_urls,
        ))

    # Prefer highest resolution H.264 as recommended default; fallback to first option.
    rec = next((q for q in options if q.codec == 'H.264'), options[0])
    rec.recommended = True
    title = str(data.get('title') or '').strip()
    author = str(data.get('uploader') or data.get('channel') or '').strip()
    cover = str(data.get('thumbnail') or '').strip()
    return options, rec.id, title, author, cover, duration


def formats(data: dict, platform: str) -> list[str]:
    """Compatibility helper returning [video_url] or [video_url, audio_url] for default quality."""
    options, default_id, _, _, _, _ = _pick_ytdlp_qualities(data, platform)
    chosen = next(q for q in options if q.id == default_id)
    return [chosen.video_candidates[0], chosen.audio_candidates[0]] if chosen.audio_candidates else [chosen.video_candidates[0]]


def _extract_ytdlp_subtitles(data: dict) -> list[dict]:
    """Extract prioritized native/auto subtitle track URLs from yt-dlp info dict."""
    if not isinstance(data, dict):
        return []
    lang_priority = ('zh-hans', 'zh-cn', 'ai-zh', 'zh', 'zh-hant', 'zh-tw', 'en', 'en-us')
    ext_priority = ('vtt', 'srt', 'json3', 'json', 'srv1', 'ttml')
    found: list[dict] = []
    seen_urls: set[str] = set()

    for bucket_name in ('subtitles', 'automatic_captions'):
        bucket = data.get(bucket_name)
        if not isinstance(bucket, dict):
            continue

        def lang_rank(lang_key: str) -> tuple[int, str]:
            lk = str(lang_key or '').lower()
            for idx, pref in enumerate(lang_priority):
                if lk == pref or lk.startswith(pref + '-'):
                    return (idx, lk)
            return (len(lang_priority), lk)

        for lang in sorted(bucket.keys(), key=lang_rank):
            tracks = bucket.get(lang)
            if not isinstance(tracks, list):
                continue
            ordered = sorted(
                (t for t in tracks if isinstance(t, dict) and str(t.get('url') or '').startswith(('https://', 'http://'))),
                key=lambda t: (
                    ext_priority.index(str(t.get('ext') or '').lower())
                    if str(t.get('ext') or '').lower() in ext_priority
                    else len(ext_priority)
                ),
            )
            for tr in ordered:
                u = str(tr.get('url') or '').strip()
                if u in seen_urls:
                    continue
                try:
                    validate(u, allow_custom_port=True)
                except Problem:
                    continue
                seen_urls.add(u)
                found.append({'lang': str(lang), 'format': str(tr.get('ext') or '').lower(), 'url': u})
                break
            if len(found) >= 4:
                return found
    return found


def via_ytdlp(platform: str, url: str, cookie_file: Path | None = None) -> InspectedVideo:
    if platform not in ('xiaohongshu', 'bilibili', 'x'):
        raise Problem(BAD_LINK)
    try:
        import yt_dlp
    except ImportError:
        raise Problem('缺少 yt-dlp 解析组件，请点击上方「一键安装缺失工具」。') from None

    allowed = (
        *SITES[platform],
        'xhscdn.com',
        'bilivideo.com',
        'bilivideo.cn',
        'hdslb.com',
        'akamaized.net',
        'szbdyd.com',
        'mountaintoys.cn',
        'api.x.com',
        'api.twitter.com',
        'cdn.syndication.twimg.com',
        'video.twimg.com',
        'pbs.twimg.com',
        'abs.twimg.com',
        'twimg.com',
    )
    proxy_url = system_http_proxy() if platform == 'x' else ''

    class OfficialOnly(yt_dlp.YoutubeDL):
        def urlopen(self, req):
            target = validate(req if isinstance(req, str) else req.url, allow_custom_port=True)
            if not belongs(target.hostname, allowed):
                raise Problem('平台返回了意外的解析地址。')
            if not proxy_url:
                public_ip(target.hostname, target.port or (443 if target.scheme == 'https' else 80))
            return super().urlopen(req)

    options = {
        'quiet': True,
        'no_warnings': False,
        'logger': Quiet(),
        'noplaylist': True,
        'cachedir': False,
        'skip_download': True,
        'socket_timeout': 15,
        'retries': 1,
        'extractor_retries': 1,
        'usenetrc': False,
        'proxy': proxy_url,
        'ignore_no_formats_error': False,
        'allow_unplayable_formats': False,
        'http_headers': {'User-Agent': UA, 'Referer': HOSTS[platform]},
    }
    if cookie_file and cookie_file.is_file():
        options['cookiefile'] = str(cookie_file)

    with OfficialOnly(options) as ydl:
        raw = ydl.extract_info(url, download=False, ie_key=EXTRACTORS[platform], process=False)
        if not isinstance(raw, dict) or raw.get('_type', 'video') != 'video':
            raise Problem(BAD_LINK)
        info = ydl.process_ie_result(raw, download=False)
        qualities, default_id, title, author, cover, duration = _pick_ytdlp_qualities(info, platform)
        audio_only = next((list(q.audio_candidates) for q in qualities if q.audio_candidates), [])
        subtitle_candidates = _extract_ytdlp_subtitles(info)
        description = str(info.get('description') or '').strip()
        return InspectedVideo(
            inspect_id=secrets.token_hex(8),
            platform=platform,
            source_url=url,
            title=title,
            author=author,
            cover_url=cover,
            duration=duration,
            referer=HOSTS[platform],
            headers={'User-Agent': UA, 'Referer': HOSTS[platform]},
            qualities=qualities,
            default_quality_id=default_id,
            description=description,
            subtitle_candidates=subtitle_candidates,
            audio_only_candidates=audio_only,
        )


def _extract_douyin_meta_and_qualities(detail: dict) -> tuple[list[QualityOption], str, str, str, list[str], int]:
    if not isinstance(detail, dict):
        return [], '', '', '', [], 0
    if detail.get('images') or detail.get('aweme_type') in (68, 150):
        raise Problem('这是抖音图文作品，本工具仅支持视频下载。')

    video = detail.get('video') or {}
    title = str(detail.get('desc') or '').strip()
    author = str((detail.get('author') or {}).get('nickname') or '').strip()
    duration_ms = video.get('duration') or detail.get('duration') or 0
    duration = int(round(float(duration_ms) / 1000.0)) if duration_ms else 0

    cover_urls: list[str] = []
    for c_key in ('cover', 'origin_cover', 'dynamic_cover'):
        for u in ((video.get(c_key) or {}).get('url_list') or []):
            if isinstance(u, str) and u.startswith(('https://', 'http://')) and u not in cover_urls:
                cover_urls.append(u)

    bit_rates = [item for item in (video.get('bit_rate') or []) if isinstance(item, dict)]
    grouped: dict[tuple[int, str], list[dict]] = {}
    for br in bit_rates:
        pa = br.get('play_addr') or {}
        urls = [u for u in (pa.get('url_list') or []) if isinstance(u, str) and u.startswith(('https://', 'http://'))]
        if not urls:
            continue
        w = int(pa.get('width') or video.get('width') or 0)
        h = int(pa.get('height') or video.get('height') or 0)
        short_side = min(w, h) if (w and h) else (h or w or 0)
        codec = 'H.265' if br.get('is_h265') == 1 else 'H.264'
        grouped.setdefault((short_side, codec), []).append(br)

    options: list[QualityOption] = []
    for idx, ((short_side, codec), group) in enumerate(
        sorted(grouped.items(), key=lambda kv: (kv[0][0], 1 if kv[0][1] == 'H.264' else 0), reverse=True)
    ):
        group.sort(key=lambda x: int(x.get('bit_rate') or 0), reverse=True)
        top = group[0]
        pa = top.get('play_addr') or {}
        w = int(pa.get('width') or video.get('width') or 0)
        h = int(pa.get('height') or video.get('height') or 0)
        fps = float(top.get('FPS') or top.get('fps') or 0)
        label, res = _resolution_label(w, h, fps)
        hint = '超清省流' if codec == 'H.265' else '通用兼容'
        urls: list[str] = []
        for item in group:
            for u in ((item.get('play_addr') or {}).get('url_list') or []):
                if isinstance(u, str) and u.startswith(('https://', 'http://')) and u not in urls:
                    urls.append(media_url(u))
        size_bytes = int(pa.get('data_size') or 0)
        options.append(QualityOption(
            id=f'q{idx + 1}',
            label=label,
            resolution=res,
            codec=codec,
            codec_hint=hint,
            size_bytes=size_bytes,
            recommended=False,
            video_candidates=urls,
        ))

    if not options:
        pa = video.get('play_addr') or {}
        play_urls = [media_url(u) for u in (pa.get('url_list') or []) if isinstance(u, str) and u.startswith(('https://', 'http://'))]
        if play_urls:
            w = int(pa.get('width') or video.get('width') or 0)
            h = int(pa.get('height') or video.get('height') or 0)
            label, res = _resolution_label(w, h)
            options.append(QualityOption(
                id='q1', label=label, resolution=res, codec='H.264', codec_hint='通用兼容',
                size_bytes=int(pa.get('data_size') or 0), recommended=True, video_candidates=play_urls,
            ))

    if not options:
        return [], '', title, author, cover_urls, duration

    rec = next((q for q in options if q.codec == 'H.264'), options[0])
    rec.recommended = True
    return options, rec.id, title, author, cover_urls, duration


def _extract_douyin_extras(detail: dict) -> tuple[list[dict], list[str]]:
    """Extract optional native subtitle tracks and original-sound audio stream from Douyin aweme_detail."""
    if not isinstance(detail, dict):
        return [], []
    video = detail.get('video') or {}
    cla_info = video.get('cla_info') or {}
    caption_infos = cla_info.get('caption_infos') or []
    subtitles: list[dict] = []
    if isinstance(caption_infos, list):
        for cap in caption_infos:
            if not isinstance(cap, dict):
                continue
            raw_u = str(cap.get('url') or '').strip()
            if not raw_u.startswith(('https://', 'http://')):
                continue
            try:
                validate(raw_u, allow_custom_port=True)
            except Problem:
                continue
            subtitles.append({
                'lang': str(cap.get('lang') or cap.get('language_code') or 'zh'),
                'format': str(cap.get('caption_format') or 'vtt').lower(),
                'url': raw_u,
            })

    audio_only: list[str] = []
    music = detail.get('music') or {}
    author = detail.get('author') or {}
    if isinstance(music, dict):
        author_uid = str(author.get('uid') or '')
        music_owner = str(music.get('owner_id') or '')
        music_title = str(music.get('title') or '')
        is_original = bool(music.get('is_original')) or bool(author_uid and music_owner == author_uid) or ('原声' in music_title)
        if is_original:
            for u in ((music.get('play_url') or {}).get('url_list') or []):
                if isinstance(u, str) and u.startswith(('https://', 'http://')):
                    try:
                        audio_only.append(media_url(u))
                    except Problem:
                        continue
    return subtitles, audio_only


def _extract_douyin_candidates(detail: dict) -> tuple[list[str], str]:
    """Compatibility helper returning default candidate URLs and title."""
    options, default_id, title, _, _, _ = _extract_douyin_meta_and_qualities(detail)
    if not options:
        return [], title
    chosen = next((q for q in options if q.id == default_id), options[0])
    return chosen.video_candidates, title


async def _async_inspect_douyin(url: str, browser_exe: str, storage_state: dict | None, progress) -> InspectedVideo:
    from playwright.async_api import async_playwright

    progress(20, '正在打开抖音作品页并读取清晰度列表…')
    detail_box: list[dict] = []
    guest_cache = STATE / 'douyin_guest_state.json'
    using_guest_cache = False
    effective_state = storage_state
    if effective_state is None and guest_cache.is_file():
        try:
            loaded = json.loads(guest_cache.read_text('utf-8'))
            if isinstance(loaded, dict) and loaded.get('cookies'):
                effective_state = loaded
                using_guest_cache = True
        except Exception:
            pass

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path=browser_exe or None,
            headless=True,
            ignore_default_args=['--enable-automation'],
            args=[
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-blink-features=AutomationControlled',
                '--headless=new',
            ],
        )
        try:
            ctx_kwargs = {'viewport': {'width': 1280, 'height': 800}, 'user_agent': UA}
            if effective_state:
                ctx_kwargs['storage_state'] = effective_state
            context = await browser.new_context(**ctx_kwargs)
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            await context.route(
                '**/*',
                lambda r: r.abort() if r.request.resource_type in ('font', 'image') else r.continue_(),
            )
            page = await context.new_page()

            async def on_response(resp):
                if 'aweme/v1/web/aweme/detail/' not in resp.url:
                    return
                try:
                    payload = json.loads(await resp.text())
                    detail = payload.get('aweme_detail') or {}
                    if detail and not detail_box:
                        detail_box.append(detail)
                except Exception:
                    pass

            pending_tasks: set[asyncio.Task] = set()

            def listener(resp):
                task = asyncio.create_task(on_response(resp))
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)

            page.on('response', listener)
            await page.goto(url, wait_until='domcontentloaded', timeout=25000)

            for _ in range(28):
                if detail_box:
                    break
                await asyncio.sleep(0.45)

            if pending_tasks:
                await asyncio.gather(*tuple(pending_tasks), return_exceptions=True)

            if detail_box:
                options, default_id, title, author, cover_urls, duration = _extract_douyin_meta_and_qualities(detail_box[0])
                subtitle_candidates, audio_only_candidates = _extract_douyin_extras(detail_box[0])
                if options:
                    if storage_state is None:
                        try:
                            STATE.mkdir(parents=True, exist_ok=True)
                            st = await context.storage_state()
                            tmp = guest_cache.with_suffix('.part')
                            tmp.write_text(json.dumps(st, ensure_ascii=False), 'utf-8')
                            tmp.replace(guest_cache)
                        except Exception:
                            pass
                    return InspectedVideo(
                        inspect_id=secrets.token_hex(8),
                        platform='douyin',
                        source_url=url,
                        title=title,
                        author=author,
                        cover_url=cover_urls[0] if cover_urls else '',
                        cover_candidates=cover_urls,
                        duration=duration,
                        referer='https://www.douyin.com/',
                        headers={'User-Agent': UA, 'Referer': 'https://www.douyin.com/'},
                        qualities=options,
                        default_quality_id=default_id,
                        description=title,
                        subtitle_candidates=subtitle_candidates,
                        audio_only_candidates=audio_only_candidates,
                    )

            dom_urls = await page.evaluate(
                """() => [...document.querySelectorAll('video, video source')]
                    .map(el => el.currentSrc || el.src || '')
                    .filter(u => u.startsWith('http') && !u.includes('douyinstatic.com'))"""
            )
            page_title = (await page.title()).replace('- 抖音', '').strip()
            body_text = ''
            try:
                body_text = await page.locator('body').inner_text(timeout=2000)
            except Exception:
                pass

            filtered_dom = []
            for u in dom_urls or []:
                try:
                    host = validate(u).hostname
                    if belongs(host, ('douyinvod.com', 'douyin.com', 'iesdouyin.com', 'byteimg.com')):
                        filtered_dom.append(media_url(u))
                except Problem:
                    continue

            if filtered_dom:
                opt = QualityOption(
                    id='q1', label='默认清晰度', resolution='', codec='MP4',
                    codec_hint='网页直出', size_bytes=0, recommended=True, video_candidates=filtered_dom,
                )
                return InspectedVideo(
                    inspect_id=secrets.token_hex(8),
                    platform='douyin',
                    source_url=url,
                    title=page_title,
                    author='',
                    cover_url='',
                    duration=0,
                    referer='https://www.douyin.com/',
                    headers={'User-Agent': UA, 'Referer': 'https://www.douyin.com/'},
                    qualities=[opt],
                    default_quality_id='q1',
                )

            if using_guest_cache:
                guest_cache.unlink(missing_ok=True)
            if re.search(r'验证码|滑块|安全验证|请先登录|登录后', body_text):
                raise Problem('抖音触发了登录或安全验证。请点击右上角「账号与登录 → 扫码登录抖音」后再试。')
            raise Problem('未能从该抖音链接提取到视频信息，可能是作品已删除、设为私密或遇到风控。')
        finally:
            await browser.close()


def inspect_douyin(url: str, progress) -> InspectedVideo:
    browser_exe, _ = find_browser()
    if not browser_exe or not importlib.util.find_spec('playwright'):
        raise Problem('抖音解析需要浏览器与 Playwright。请点击上方「一键安装缺失工具」后重试。')
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    storage_state = creds.load_platform_storage_state('douyin')
    return asyncio.run(_async_inspect_douyin(url, browser_exe, storage_state, progress))


def _extract_xhs_note_card(payload) -> tuple[str, dict] | None:
    if not isinstance(payload, (dict, list)):
        return None
    queue = [payload]
    visited: set[int] = set()
    while queue:
        cur = queue.pop(0)
        marker = id(cur)
        if marker in visited:
            continue
        visited.add(marker)
        if isinstance(cur, dict):
            if isinstance(cur.get('note_card'), dict):
                return str(cur.get('id') or cur.get('note_id') or ''), cur['note_card']
            if isinstance(cur.get('noteCard'), dict):
                return str(cur.get('id') or cur.get('noteId') or ''), cur['noteCard']
            if 'video' in cur and ('title' in cur or 'desc' in cur) and isinstance(cur.get('video'), dict):
                return str(cur.get('noteId') or cur.get('id') or ''), cur
            for v in cur.values():
                if isinstance(v, (dict, list)):
                    queue.append(v)
        elif isinstance(cur, list):
            for v in cur[:20]:
                if isinstance(v, (dict, list)):
                    queue.append(v)
    return None


def _extract_xhs_meta_and_qualities(card: dict) -> tuple[list[QualityOption], str, str, str, str, int, bool]:
    title = str(card.get('title') or card.get('desc') or '').strip()
    author = str((card.get('user') or {}).get('nickname') or (card.get('user') or {}).get('nickName') or '').strip()
    cover = ''
    for item in card.get('imageList') or card.get('image_list') or []:
        if isinstance(item, dict):
            for k in ('urlDefault', 'url_default', 'urlPre', 'url_pre', 'url'):
                u = item.get(k)
                if isinstance(u, str) and u.startswith('http'):
                    cover = u
                    break
        if cover:
            break

    video = card.get('video') or {}
    capa = video.get('capa') or {}
    duration = int(round(float(capa.get('duration') or video.get('duration') or 0)))

    options: list[QualityOption] = []
    media = video.get('media') or {}
    stream = media.get('stream') or video.get('stream') or {}
    idx = 0
    if isinstance(stream, dict):
        for codec_key, codec_label, hint in (
            ('h264', 'H.264', '通用兼容'),
            ('h265', 'H.265', '超清省流'),
            ('av1', 'AV1', '高压缩比'),
        ):
            entries = stream.get(codec_key) or []
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                urls: list[str] = []
                for key in ('masterUrl', 'master_url', 'url'):
                    u = item.get(key)
                    if isinstance(u, str) and u.startswith(('https://', 'http://')) and u not in urls:
                        urls.append(media_url(u))
                for bu in item.get('backupUrls') or item.get('backup_urls') or []:
                    if isinstance(bu, str) and bu.startswith(('https://', 'http://')) and bu not in urls:
                        urls.append(media_url(bu))
                if not urls:
                    continue
                idx += 1
                w = int(item.get('width') or 0)
                h = int(item.get('height') or 0)
                label, res = _resolution_label(w, h)
                size_bytes = int(item.get('size') or 0)
                options.append(QualityOption(
                    id=f'q{idx}',
                    label=label,
                    resolution=res,
                    codec=codec_label,
                    codec_hint=hint,
                    size_bytes=size_bytes,
                    recommended=False,
                    video_candidates=urls,
                ))

    consumer = video.get('consumer') or {}
    origin_key = consumer.get('originVideoKey') or consumer.get('origin_video_key')
    if not options and isinstance(origin_key, str) and origin_key.strip():
        cdn_url = media_url('https://sns-video-bd.xhscdn.com/' + origin_key.strip().lstrip('/'))
        options.append(QualityOption(
            id='q1', label='原画', resolution='', codec='MP4', codec_hint='通用兼容',
            size_bytes=0, recommended=True, video_candidates=[cdn_url],
        ))

    if options:
        options.sort(
            key=lambda q: (
                int(q.resolution.split('x')[0]) * int(q.resolution.split('x')[1]) if 'x' in q.resolution else 0,
                1 if q.codec == 'H.264' else 0,
                q.size_bytes,
            ),
            reverse=True,
        )
        rec = next((q for q in options if q.codec == 'H.264'), options[0])
        rec.recommended = True
        return options, rec.id, title, author, cover, duration, False

    is_image_note = bool(card.get('imageList') or card.get('image_list'))
    return [], '', title, author, cover, duration, is_image_note


async def _async_inspect_xhs_playwright(url: str, browser_exe: str, storage_state: dict | None, progress) -> InspectedVideo:
    from playwright.async_api import async_playwright

    progress(24, '正在通过内置浏览器读取小红书视频信息…')
    captured: list[dict] = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path=browser_exe or None,
            headless=True,
            ignore_default_args=['--enable-automation'],
            args=[
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-blink-features=AutomationControlled',
                '--headless=new',
            ],
        )
        try:
            ctx_kwargs = {'viewport': {'width': 1280, 'height': 800}, 'user_agent': UA}
            if storage_state:
                ctx_kwargs['storage_state'] = storage_state
            context = await browser.new_context(**ctx_kwargs)
            await context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            page = await context.new_page()

            async def on_response(resp):
                if 'xiaohongshu.com' not in resp.url or 'note' not in resp.url:
                    return
                try:
                    txt = await resp.text()
                    if txt.startswith('{'):
                        found = _extract_xhs_note_card(json.loads(txt))
                        if found:
                            captured.append(found[1])
                except Exception:
                    pass

            pending_tasks: set[asyncio.Task] = set()

            def listener(resp):
                t = asyncio.create_task(on_response(resp))
                pending_tasks.add(t)
                t.add_done_callback(pending_tasks.discard)

            page.on('response', listener)
            await page.goto(url, wait_until='domcontentloaded', timeout=25000)
            try:
                await page.wait_for_load_state('networkidle', timeout=6000)
            except Exception:
                pass
            if pending_tasks:
                await asyncio.gather(*tuple(pending_tasks), return_exceptions=True)

            for card in captured:
                options, default_id, title, author, cover, duration, is_img = _extract_xhs_meta_and_qualities(card)
                if options:
                    desc = str(card.get('desc') or title or '').strip()
                    return InspectedVideo(
                        inspect_id=secrets.token_hex(8),
                        platform='xiaohongshu',
                        source_url=url,
                        title=title,
                        author=author,
                        cover_url=cover,
                        duration=duration,
                        referer=HOSTS['xiaohongshu'],
                        headers={'User-Agent': UA, 'Referer': HOSTS['xiaohongshu']},
                        qualities=options,
                        default_quality_id=default_id,
                        description=desc,
                    )
                if is_img:
                    raise Problem('这是小红书图文笔记，没有可下载的视频。')

            state_payload = await page.evaluate(
                """() => {
                    for (const c of [window.__INITIAL_STATE__, window.__INITIAL_SSR_STATE__]) {
                        if (!c) continue;
                        try { return JSON.parse(JSON.stringify(c)); } catch {}
                    }
                    return null;
                }"""
            )
            found = _extract_xhs_note_card(state_payload)
            if found:
                options, default_id, title, author, cover, duration, is_img = _extract_xhs_meta_and_qualities(found[1])
                if options:
                    desc = str(found[1].get('desc') or title or '').strip()
                    return InspectedVideo(
                        inspect_id=secrets.token_hex(8),
                        platform='xiaohongshu',
                        source_url=url,
                        title=title,
                        author=author,
                        cover_url=cover,
                        duration=duration,
                        referer=HOSTS['xiaohongshu'],
                        headers={'User-Agent': UA, 'Referer': HOSTS['xiaohongshu']},
                        qualities=options,
                        default_quality_id=default_id,
                        description=desc,
                    )
                if is_img:
                    raise Problem('这是小红书图文笔记，没有可下载的视频。')

            html = await page.content()
            dom_video = await page.evaluate(
                "() => { const v = document.querySelector('video'); return v ? (v.currentSrc || v.src || '') : ''; }"
            )
            candidates = []
            if isinstance(dom_video, str) and dom_video.startswith('http'):
                candidates.append(dom_video)
            for m in re.findall(r'"masterUrl"\s*:\s*"(https?://[^"]+)"', html):
                cleaned = m.replace('\\u002F', '/').replace('\\/', '/')
                if cleaned not in candidates:
                    candidates.append(cleaned)
            if candidates:
                page_title = (await page.title()).replace('- 小红书', '').strip()
                og_cover = ''
                try:
                    og_cover = await page.locator("meta[property='og:image']").get_attribute('content') or ''
                except Exception:
                    pass
                opt = QualityOption(
                    id='q1', label='原画', resolution='', codec='MP4',
                    codec_hint='通用兼容', size_bytes=0, recommended=True,
                    video_candidates=[media_url(u) for u in candidates],
                )
                return InspectedVideo(
                    inspect_id=secrets.token_hex(8),
                    platform='xiaohongshu',
                    source_url=url,
                    title=page_title,
                    author='',
                    cover_url=og_cover,
                    duration=0,
                    referer=HOSTS['xiaohongshu'],
                    headers={'User-Agent': UA, 'Referer': HOSTS['xiaohongshu']},
                    qualities=[opt],
                    default_quality_id='q1',
                )

            body_text = ''
            try:
                body_text = await page.locator('body').inner_text(timeout=2000)
            except Exception:
                pass
            if re.search(r'登录后|扫码登录|请登录|当前笔记暂时无法浏览', body_text):
                raise Problem('小红书需要登录后才能访问该作品。请在「账号与登录 → 扫码登录小红书」后再试。')
            raise Problem('未能解析这条小红书视频，请保留完整分享链接或登录后重试。')
        finally:
            await browser.close()


def inspect_xiaohongshu(url: str, progress) -> InspectedVideo:
    progress(16, '正在解析小红书视频信息与清晰度…')
    try:
        with tempfile.TemporaryDirectory(prefix='xhs-ck-', dir=STATE) as tmp:
            cookie_temp = creds.export_netscape_cookies('xiaohongshu', Path(tmp) / 'cookies.txt')
            try:
                return via_ytdlp('xiaohongshu', url, cookie_temp)
            except Problem:
                raise
            except Exception:
                pass
    except Problem:
        raise
    except Exception:
        pass

    browser_exe, _ = find_browser()
    if browser_exe and importlib.util.find_spec('playwright'):
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        return asyncio.run(_async_inspect_xhs_playwright(url, browser_exe, creds.load_platform_storage_state('xiaohongshu'), progress))

    raise Problem('未能解析这条小红书链接。请确保已安装配套工具，并保留分享链接的完整参数或登录小红书后重试。')


def inspect_bilibili(url: str, progress) -> InspectedVideo:
    progress(18, '正在解析哔哩哔哩视频信息与清晰度…')
    STATE.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='bili-ck-', dir=STATE) as tmp:
        cookie_file = creds.export_netscape_cookies('bilibili', Path(tmp) / 'cookies.txt')
        try:
            return via_ytdlp('bilibili', url, cookie_file)
        except Problem:
            raise
        except Exception:
            raise Problem('B 站视频解析失败。请确认链接是公开普通视频；如需高画质或会员限制，可先在「账号与登录」扫码登录 B 站。') from None


def inspect_wechat_channels(url: str, progress) -> InspectedVideo:
    cfg = creds.load_config()
    yb_cookie = cfg['wechat_yuanbao_cookie']
    api_base = cfg['wechat_api_base']
    api_token = cfg['wechat_api_token']
    errors: list[str] = []
    res: dict | None = None

    if yb_cookie:
        progress(18, '正在解析视频号信息与清晰度…')
        try:
            res = channels_via_yuanbao(url, yb_cookie)
        except Problem as exc:
            errors.append(str(exc))

    if res is None and api_base:
        progress(22, '正在通过备用解析服务读取视频号信息…')
        try:
            res = channels(url, api_base, api_token)
        except Problem as exc:
            errors.append(str(exc))

    if res is None:
        if not errors:
            raise Problem('微信视频号需先在右上角「账号与登录」免费微信扫码登录一次腾讯元宝。')
        raise Problem('；'.join(errors))

    streams = res.get('streams') or []
    qualities: list[QualityOption] = []
    for idx, st in enumerate(streams):
        qualities.append(QualityOption(
            id=f'q{idx + 1}',
            label=st.get('label') or '原画',
            resolution='',
            codec=st.get('codec') or 'MP4',
            codec_hint=st.get('hint') or '通用兼容',
            size_bytes=0,
            recommended=(idx == 0),
            video_candidates=[st['url']],
            decrypt_key=st.get('decrypt_key'),
        ))
    if not qualities and res.get('urls'):
        qualities.append(QualityOption(
            id='q1', label='原画', resolution='', codec='MP4', codec_hint='通用兼容',
            size_bytes=0, recommended=True, video_candidates=list(res['urls']), decrypt_key=res.get('decrypt_key'),
        ))

    return InspectedVideo(
        inspect_id=secrets.token_hex(8),
        platform='wechat_channels',
        source_url=url,
        title=res.get('title', ''),
        author=res.get('author', ''),
        cover_url=res.get('cover_url', ''),
        duration=int(res.get('duration') or 0),
        referer='',
        headers={},
        qualities=qualities,
        default_quality_id=qualities[0].id,
        description=res.get('title', ''),
    )


def _build_x_qualities_from_fx(data: dict) -> list[QualityOption]:
    duration = int(data.get('duration') or 0)
    streams = list(data.get('streams') or [])
    grouped: dict[int, list[dict]] = {}
    for st in streams:
        w = int(st.get('width') or 0)
        h = int(st.get('height') or 0)
        short_side = min(w, h) if (w and h) else (h or w or 0)
        grouped.setdefault(short_side, []).append(st)

    options: list[QualityOption] = []
    for idx, (short_side, group) in enumerate(sorted(grouped.items(), key=lambda kv: kv[0], reverse=True)):
        group.sort(key=lambda s: int(s.get('bitrate') or 0), reverse=True)
        top = group[0]
        w = int(top.get('width') or 0)
        h = int(top.get('height') or 0)
        label, res = _resolution_label(w, h)
        br = int(top.get('bitrate') or 0)
        est = int(br / 8 * duration) if (br and duration) else 0
        urls: list[str] = []
        for item in group:
            u = item.get('url')
            if u and u not in urls:
                urls.append(u)
        options.append(QualityOption(
            id=f'q{idx + 1}',
            label=label,
            resolution=res,
            codec='H.264',
            codec_hint='通用兼容',
            size_bytes=est,
            recommended=(idx == 0),
            video_candidates=urls,
        ))
    return options


def inspect_x(url: str, progress) -> InspectedVideo:
    progress(16, '正在解析 X（Twitter）视频信息与清晰度…')
    STATE.mkdir(exist_ok=True)
    last_err: Exception | None = None
    try:
        with tempfile.TemporaryDirectory(prefix='x-ck-', dir=STATE) as tmp:
            cookie_file = creds.export_netscape_cookies('x', Path(tmp) / 'cookies.txt')
            return via_ytdlp('x', url, cookie_file)
    except Problem as exc:
        last_err = exc
    except Exception as exc:
        last_err = exc

    progress(28, '正在切换 X 备用解析通道…')
    try:
        fx = x_via_fxtwitter(url)
        options = _build_x_qualities_from_fx(fx)
        if not options:
            raise Problem('未在这条 X 推文中找到可下载的视频清晰度。')
        return InspectedVideo(
            inspect_id=secrets.token_hex(8),
            platform='x',
            source_url=url,
            title=fx.get('title') or 'X视频',
            author=fx.get('author') or '',
            cover_url=fx.get('cover_url') or '',
            duration=int(fx.get('duration') or 0),
            referer=HOSTS['x'],
            headers={'User-Agent': UA, 'Referer': HOSTS['x']},
            qualities=options,
            default_quality_id=options[0].id,
            description=fx.get('description') or '',
        )
    except Problem as exc:
        if not system_http_proxy():
            raise Problem('无法连接到 X，请确认本机已开启代理后再试。') from None
        raise exc from None
    except Exception:
        if not system_http_proxy():
            raise Problem('无法连接到 X，请确认本机已开启代理后再试。') from None
        if isinstance(last_err, Problem):
            raise last_err from None
        raise Problem('未能解析这条 X 推文，请确认推文为公开视频且代理连接正常。') from None


def inspect_video(platform: str, url: str, progress) -> InspectedVideo:
    if platform == 'wechat_channels':
        return inspect_wechat_channels(url, progress)
    progress(10, '正在展开并验证分享链接…')
    expanded_url = expand(platform, url)
    if platform == 'douyin':
        return inspect_douyin(expanded_url, progress)
    if platform == 'xiaohongshu':
        return inspect_xiaohongshu(expanded_url, progress)
    if platform == 'bilibili':
        return inspect_bilibili(expanded_url, progress)
    if platform == 'x':
        return inspect_x(expanded_url, progress)
    raise Problem(BAD_LINK)


def resolve(platform: str, url: str, progress) -> ResolvedMedia:
    """Resolve and pick default quality immediately (one-shot compatibility entry)."""
    inspected = inspect_video(platform, url, progress)
    return media_for_quality(inspected, inspected.default_quality_id)
