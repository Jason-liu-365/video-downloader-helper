"""Stream transfer with candidate fallback, optional WeChat decryption, FFmpeg mux/verify, and history."""
from __future__ import annotations

import json
import subprocess
import tempfile
import time
import urllib.parse as U
from pathlib import Path

from engines import ResolvedMedia, ffmpeg, resolve
from sources import (
    HOSTS,
    LABELS,
    MAX_BYTES,
    OUT,
    REDIRECT,
    STATE,
    UA,
    Problem,
    decrypt_wechat_channels_file,
    media_url,
    normalize,
    request,
    safe_filename,
    short,
    validate,
)

HISTORY_FILE = STATE / 'history.json'


def load_history() -> list[dict]:
    if not HISTORY_FILE.is_file():
        return []
    try:
        items = json.loads(HISTORY_FILE.read_text('utf-8'))
        if not isinstance(items, list):
            return []
        valid = []
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get('filename') or '')
            if not name or any(sep in name for sep in ('/', '\\', '..')):
                continue
            target = OUT / name
            if target.is_file():
                valid.append({
                    'filename': name,
                    'platform': str(item.get('platform') or ''),
                    'title': str(item.get('title') or ''),
                    'size': int(item.get('size') or target.stat().st_size),
                    'savedAt': str(item.get('savedAt') or ''),
                })
        return valid[:30]
    except Exception:
        return []


def append_history(entry: dict) -> list[dict]:
    STATE.mkdir(parents=True, exist_ok=True)
    current = load_history()
    filtered = [x for x in current if x.get('filename') != entry.get('filename')]
    updated = [entry, *filtered][:30]
    tmp = HISTORY_FILE.with_suffix('.part')
    tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2), 'utf-8')
    tmp.replace(HISTORY_FILE)
    return updated


def remove_history(filename: str) -> list[dict]:
    STATE.mkdir(parents=True, exist_ok=True)
    current = load_history()
    updated = [x for x in current if x.get('filename') != filename]
    tmp = HISTORY_FILE.with_suffix('.part')
    tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2), 'utf-8')
    tmp.replace(HISTORY_FILE)
    return updated


def transfer(
    url: str,
    destination: Path,
    referer: str,
    progress,
    extra_headers: dict | None = None,
    *,
    allow_encrypted: bool = False,
    use_proxy: bool = False,
) -> None:
    req_headers = {'User-Agent': UA, 'Referer': referer, 'Accept': '*/*', **(extra_headers or {})}
    for _ in range(6):
        media_url(url, allow_encrypted=allow_encrypted)
        with request(url, headers=req_headers, allow_custom_port=True, use_proxy=use_proxy) as r:
            if r.status in REDIRECT and r.getheader('Location'):
                url = U.urljoin(url, r.getheader('Location'))
                continue
            if r.status not in (200, 206):
                raise Problem('媒体服务器返回 HTTP %d。请确认链接未过期后重试。' % r.status)
            ctype = (r.getheader('Content-Type') or '').lower()
            if ctype.startswith(('text/', 'application/json', 'application/xhtml', 'image/')):
                raise Problem('下载地址返回网页、图片或错误信息，不是视频文件。')
            length = int(r.getheader('Content-Length') or 0)
            if length > MAX_BYTES:
                raise Problem('单路媒体超过 4 GB，本地精简版暂不处理。')
            total = 0
            with destination.open('wb') as f:
                while True:
                    data = r.read(256 * 1024)
                    if not data:
                        break
                    total += len(data)
                    if total > MAX_BYTES:
                        raise Problem('单路媒体超过 4 GB，本地精简版暂不处理。')
                    f.write(data)
                    progress(total, length)
            if not total or (length and total != length):
                raise Problem('没有下载完整文件，请检查网络或链接有效期。')
            return
    raise Problem('媒体链接重定向次数过多。')


def transfer_with_fallback(
    candidates: list[str],
    destination: Path,
    referer: str,
    progress,
    extra_headers: dict | None = None,
    *,
    allow_encrypted: bool = False,
    use_proxy: bool = False,
) -> None:
    if not candidates:
        raise Problem('未获取到可下载的视频直链。')
    last_err: Problem | None = None
    for idx, candidate in enumerate(candidates):
        try:
            if destination.exists():
                destination.unlink()
            transfer(candidate, destination, referer, progress, extra_headers, allow_encrypted=allow_encrypted, use_proxy=use_proxy)
            return
        except Problem as exc:
            last_err = exc
            if idx + 1 < len(candidates):
                continue
    raise last_err or Problem('视频下载失败。')


def run_ff(ff: str, args: list[str], timeout: int = 300):
    return subprocess.run(
        [ff, '-nostdin', '-hide_banner', '-loglevel', 'error', '-xerror', *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )


def save(media: ResolvedMedia, progress) -> dict:
    ff = ffmpeg()
    if not ff:
        raise Problem('缺少 FFmpeg，请点击页面上方「一键安装缺失工具」。')
    if not media.video_candidates:
        raise Problem('未找到可用的视频流。')

    OUT.mkdir(parents=True, exist_ok=True)
    tracks: list[list[str]] = [media.video_candidates]
    if media.audio_candidates:
        tracks.append(media.audio_candidates)

    referer = media.referer or HOSTS.get(media.platform, '')
    allow_encrypted = media.platform == 'wechat_channels'
    use_proxy = media.platform == 'x'

    with tempfile.TemporaryDirectory(prefix='.partial-', dir=OUT) as temp:
        ff_inputs: list[str] = []
        for idx, candidates in enumerate(tracks):
            part_path = Path(temp) / f'source{idx}.part'

            def report(n: int, length: int, track_idx: int = idx):
                ratio = (n / length) if length else 0
                desc = ('正在下载音频' if track_idx else '正在下载视频') + (' · %.1f MB' % (n / 1024**2) if n else '…')
                pct = min(85, int(22 + 63 * (track_idx + ratio) / len(tracks)))
                progress(pct, desc)

            report(0, 0)
            transfer_with_fallback(
                candidates,
                part_path,
                referer,
                report,
                media.headers,
                allow_encrypted=allow_encrypted,
                use_proxy=use_proxy,
            )
            if idx == 0 and media.decrypt_key:
                progress(86, '正在解密视频号媒体流…')
                decrypt_wechat_channels_file(part_path, media.decrypt_key)
            ff_inputs.extend(['-protocol_whitelist', 'file', '-format_whitelist', 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,flv,mpegts', '-i', str(part_path)])

        progress(88, '正在整理并封装 MP4…')
        mp4 = Path(temp) / 'verified.mp4'
        map_args = ['-map', '0:v:0', '-map', '1:a:0' if len(tracks) == 2 else '0:a:0?']
        mux = run_ff(ff, [*ff_inputs, *map_args, '-map_metadata', '-1', '-c', 'copy', '-movflags', '+faststart', '-f', 'mp4', str(mp4)])
        if (mux.returncode or not mp4.is_file() or mp4.stat().st_size < 256) and len(tracks) == 1:
            mp4.unlink(missing_ok=True)
            mux = run_ff(ff, ['-fflags', '+genpts', *ff_inputs, *map_args, '-map_metadata', '-1', '-c', 'copy', '-movflags', '+faststart', '-f', 'mp4', str(mp4)])
        if mux.returncode or not mp4.is_file() or mp4.stat().st_size < 256:
            raise Problem('下载的文件无法封装为标准 MP4，请确认链接有效且可正常播放。')

        progress(95, '正在校验视频可解码性…')
        check = run_ff(
            ff,
            ['-protocol_whitelist', 'file', '-i', str(mp4), '-map', '0:v:0', '-frames:v', '1', '-vf', 'scale=4:4', '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1'],
            40,
        )
        if check.returncode or len(check.stdout) < 48:
            raise Problem('视频无法正常解码，未保留损坏的成品文件。')

        filename = safe_filename(media.platform, media.title)
        final = OUT / filename
        while final.exists():
            filename = safe_filename(media.platform, '')
            final = OUT / filename
        mp4.replace(final)
        size = final.stat().st_size
        append_history({
            'filename': final.name,
            'platform': media.platform,
            'title': media.title or final.stem,
            'size': size,
            'savedAt': time.strftime('%Y-%m-%d %H:%M:%S'),
        })
        return {'filename': final.name, 'title': media.title or final.stem, 'size': size}


def download_resolved(media: ResolvedMedia, progress) -> dict:
    if not ffmpeg():
        raise Problem('缺少 FFmpeg，请点击页面上方「一键安装缺失工具」。')
    return save(media, progress)


def download(platform: str, url: str, progress) -> dict:
    if not ffmpeg():
        raise Problem('缺少 FFmpeg，请点击页面上方「一键安装缺失工具」。')
    if platform != 'wechat_channels' and not short(platform, validate(url)):
        normalize(platform, url)
    resolved = resolve(platform, url, progress)
    return save(resolved, progress)
