"""Transcript extraction: native subtitle first, lightweight temp audio + OpenAI-compatible ASR fallback."""
from __future__ import annotations

import json
import re
import secrets
import tempfile
import urllib.parse as U
from pathlib import Path

import credentials as creds
import downloader as dl
from engines import InspectedVideo, QualityOption, ffmpeg
from sources import (
    HOSTS,
    REDIRECT,
    UA,
    Problem,
    base_url,
    decrypt_wechat_channels_file,
    request,
    validate,
)

MAX_SUBTITLE_BYTES = 2 * 1024 * 1024
MAX_ASR_SEGMENT_BYTES = 18 * 1024 * 1024
ASR_SEGMENT_SECONDS = 900


def _strip_tags(text: str) -> str:
    return re.sub(r'<[^>]+>', '', text or '').strip()


def _dedupe_lines(lines: list[str]) -> str:
    cleaned: list[str] = []
    for raw in lines:
        line = re.sub(r'\s+', ' ', raw).strip()
        if not line:
            continue
        if cleaned and cleaned[-1] == line:
            continue
        cleaned.append(line)
    return '\n'.join(cleaned).strip()


def _parse_subtitle_text(raw: str, fmt: str = '') -> str:
    """Convert Bilibili JSON, YouTube/yt-dlp json3, WebVTT, or SRT subtitle payload into clean text."""
    text = (raw or '').lstrip('\ufeff').strip()
    if not text:
        return ''
    fmt_low = (fmt or '').lower()

    if fmt_low in ('json', 'json3') or text.startswith('{'):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            lines: list[str] = []
            body = data.get('body')
            if isinstance(body, list):
                for item in body:
                    if isinstance(item, dict) and item.get('content'):
                        lines.append(str(item['content']))
                if lines:
                    return _dedupe_lines(lines)
            events = data.get('events')
            if isinstance(events, list):
                for ev in events:
                    if not isinstance(ev, dict):
                        continue
                    segs = ev.get('segs')
                    if isinstance(segs, list):
                        chunk = ''.join(str(s.get('utf8') or '') for s in segs if isinstance(s, dict))
                        chunk = chunk.replace('\n', ' ').strip()
                        if chunk:
                            lines.append(chunk)
                if lines:
                    return _dedupe_lines(lines)

    # WebVTT / SRT / plain text fallback
    lines = []
    in_note = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            in_note = False
            continue
        if in_note:
            continue
        if line.upper().startswith('WEBVTT') or line.upper().startswith(('KIND:', 'LANGUAGE:')):
            continue
        if line.upper().startswith('NOTE'):
            in_note = True
            continue
        if re.fullmatch(r'\d+', line):
            continue
        if '-->' in line:
            continue
        stripped = _strip_tags(line)
        if stripped:
            lines.append(stripped)
    return _dedupe_lines(lines)


def _fetch_text_url(url: str, *, referer: str = '', use_proxy: bool = False, extra_headers: dict | None = None) -> str:
    cur = url
    hdrs = {'User-Agent': UA, 'Accept': 'text/plain,application/json,text/vtt,*/*', **(extra_headers or {})}
    if referer:
        hdrs['Referer'] = referer
    for _ in range(4):
        validate(cur, allow_custom_port=True)
        with request(cur, headers=hdrs, allow_custom_port=True, use_proxy=use_proxy, timeout=20) as res:
            if res.status in REDIRECT and res.getheader('Location'):
                cur = U.urljoin(cur, res.getheader('Location'))
                continue
            if not (200 <= res.status < 300):
                return ''
            raw = res.read(MAX_SUBTITLE_BYTES + 1)
            if not raw or len(raw) > MAX_SUBTITLE_BYTES:
                return ''
            return raw.decode('utf-8', errors='replace')
    return ''


def _fetch_bilibili_cookie_subtitles(source_url: str) -> list[dict]:
    """Optional extra lookup for Bilibili native/AI subtitles when logged in."""
    bili_cookie = creds.load_config()['bilibili_cookie']
    if not bili_cookie:
        return []
    m = re.search(r'/video/(BV[a-zA-Z0-9]{10})', source_url or '', re.I)
    if not m:
        return []
    bvid = 'BV' + m.group(1)[2:]
    hdrs = {'Cookie': bili_cookie, 'Referer': HOSTS['bilibili']}
    try:
        view_raw = _fetch_text_url(
            f'https://api.bilibili.com/x/web-interface/view?bvid={bvid}',
            referer=HOSTS['bilibili'],
            extra_headers=hdrs,
        )
        view_data = json.loads(view_raw) if view_raw else {}
        d = view_data.get('data') or {}
        aid, cid = d.get('aid'), d.get('cid')
        if not (aid and cid):
            return []
        for api in (
            f'https://api.bilibili.com/x/player/v2?aid={aid}&cid={cid}',
            f'https://api.bilibili.com/x/player/wbi/v2?aid={aid}&cid={cid}',
        ):
            p_raw = _fetch_text_url(api, referer=HOSTS['bilibili'], extra_headers=hdrs)
            if not p_raw:
                continue
            p_data = json.loads(p_raw)
            subs = (((p_data.get('data') or {}).get('subtitle') or {}).get('subtitles') or [])
            out: list[dict] = []
            for item in subs:
                if not isinstance(item, dict):
                    continue
                su = str(item.get('subtitle_url') or '').strip()
                if su.startswith('//'):
                    su = 'https:' + su
                if su.startswith(('https://', 'http://')):
                    out.append({'lang': str(item.get('lan') or 'zh'), 'format': 'json', 'url': su})
            if out:
                return out
    except Exception:
        return []
    return []


def _try_fetch_native_subtitle(inspected: InspectedVideo, progress) -> tuple[str, str]:
    """Return (text, lang) if a native/auto subtitle track is available without downloading media."""
    candidates = list(inspected.subtitle_candidates or [])
    if not candidates and inspected.platform == 'bilibili':
        candidates = _fetch_bilibili_cookie_subtitles(inspected.source_url)
    if not candidates:
        return '', ''
    progress(22, '检测到平台原生字幕，正在极速提取（无需下载视频）…')
    referer = inspected.referer or HOSTS.get(inspected.platform, '')
    use_proxy = inspected.platform == 'x'
    for cand in candidates:
        url = str(cand.get('url') or '').strip()
        if not url:
            continue
        try:
            raw = _fetch_text_url(url, referer=referer, use_proxy=use_proxy)
            parsed = _parse_subtitle_text(raw, str(cand.get('format') or ''))
            if len(parsed) >= 2:
                return parsed, str(cand.get('lang') or '')
        except Exception:
            continue
    return '', ''


def _quality_weight(q: QualityOption) -> tuple[int, int, int]:
    """Sort key picking the lightest media stream for audio extraction."""
    area = 0
    if q.resolution and 'x' in q.resolution:
        parts = q.resolution.lower().split('x', 1)
        try:
            area = int(parts[0]) * int(parts[1])
        except ValueError:
            area = 0
    if not area:
        lbl = q.label or ''
        for token, score in (
            ('4K', 8000), ('2K', 6000), ('1080', 4000), ('720', 2000),
            ('标准画质', 1500), ('H.265 高清', 1200), ('540', 1000), ('480', 800),
            ('360', 500), ('原画', 9000),
        ):
            if token in lbl:
                area = score
                break
        if not area:
            area = 5000
    if q.size_bytes and q.size_bytes > 0:
        return (0, int(q.size_bytes), area)
    return (1, area, 0)


def _pick_lightest_audio_source(inspected: InspectedVideo) -> tuple[list[str], str | int | None, str]:
    """Return (candidate_urls, decrypt_key, source_desc) minimizing downloaded bytes."""
    if inspected.audio_only_candidates:
        return list(inspected.audio_only_candidates), None, '纯音频流'
    for q in inspected.qualities:
        if q.audio_candidates:
            return list(q.audio_candidates), None, '纯音频流'
    if not inspected.qualities:
        raise Problem('未找到可用于提取语音的音视频流。')
    chosen = min(inspected.qualities, key=_quality_weight)
    return list(chosen.video_candidates), chosen.decrypt_key, f'轻量流 · {chosen.label}'


def _extract_light_mp3_segments(inspected: InspectedVideo, temp_dir: Path, progress) -> tuple[list[Path], str]:
    ff = ffmpeg()
    if not ff:
        raise Problem('缺少 FFmpeg，请点击页面上方「一键安装缺失工具」。')
    candidates, decrypt_key, source_desc = _pick_lightest_audio_source(inspected)
    referer = inspected.referer or HOSTS.get(inspected.platform, '')
    use_proxy = inspected.platform == 'x'
    allow_encrypted = inspected.platform == 'wechat_channels'
    part_path = temp_dir / 'source.part'

    def report(n: int, length: int):
        ratio = (n / length) if length else 0
        pct = min(56, int(28 + 28 * ratio))
        size_txt = (' · %.1f MB' % (n / 1024**2)) if n else '…'
        progress(pct, f'正在拉取{source_desc}（临时处理，不保存视频）{size_txt}')

    report(0, 0)
    dl.transfer_with_fallback(
        candidates,
        part_path,
        referer,
        report,
        inspected.headers,
        allow_encrypted=allow_encrypted,
        use_proxy=use_proxy,
    )
    if decrypt_key:
        progress(60, '正在临时解密视频号媒体流…')
        decrypt_wechat_channels_file(part_path, decrypt_key)

    progress(64, '正在抽离轻量语音轨…')
    mp3_path = temp_dir / 'audio.mp3'
    res = dl.run_ff(
        ff,
        [
            '-i', str(part_path),
            '-vn', '-ac', '1', '-ar', '16000', '-b:a', '32k',
            '-f', 'mp3', str(mp3_path),
        ],
        timeout=180,
    )
    part_path.unlink(missing_ok=True)
    if res.returncode or not mp3_path.is_file() or mp3_path.stat().st_size < 128:
        raise Problem('未能从该视频中提取到有效音轨（可能是静音或无音轨视频）。')

    if mp3_path.stat().st_size <= MAX_ASR_SEGMENT_BYTES:
        return [mp3_path], source_desc

    progress(68, '音频较长，正在自动分段识别…')
    pattern = str(temp_dir / 'seg_%03d.mp3')
    seg_res = dl.run_ff(
        ff,
        ['-i', str(mp3_path), '-f', 'segment', '-segment_time', str(ASR_SEGMENT_SECONDS), '-c', 'copy', pattern],
        timeout=180,
    )
    segments = sorted(temp_dir.glob('seg_*.mp3'))
    if seg_res.returncode or not segments:
        return [mp3_path], source_desc
    return segments, source_desc


def _build_multipart(fields: list[tuple[str, str]], file_field: str, filename: str, file_bytes: bytes, content_type: str) -> tuple[bytes, str]:
    boundary = '----VideoDLForm' + secrets.token_hex(12)
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(
            (
                f'--{boundary}\r\n'
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f'{value}\r\n'
            ).encode('utf-8')
        )
    chunks.append(
        (
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            f'Content-Type: {content_type}\r\n\r\n'
        ).encode('utf-8')
    )
    chunks.append(file_bytes)
    chunks.append(f'\r\n--{boundary}--\r\n'.encode('utf-8'))
    return b''.join(chunks), f'multipart/form-data; boundary={boundary}'


_SENSEVOICE_NOISE = re.compile(r'[\U0001F300-\U0001FAFF\u2600-\u27BF]+|<\|[^|>]+\|>')


def _clean_asr_text(text: str) -> str:
    """Strip SenseVoice event/emotion emojis and tags while preserving real speech text."""
    cleaned = _SENSEVOICE_NOISE.sub('', text or '').strip()
    if not re.search(r'[A-Za-z0-9\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]', cleaned):
        return ''
    return cleaned


def _transcribe_mp3_file(mp3_path: Path, api_base: str, api_key: str, model: str) -> str:
    clean_base = base_url(api_base)
    if not clean_base:
        raise Problem('请在「账号与登录」中配置有效的语音识别服务地址。')
    endpoint = clean_base if clean_base.endswith('/audio/transcriptions') else clean_base + '/audio/transcriptions'
    audio_bytes = mp3_path.read_bytes()
    body, content_type = _build_multipart(
        [('model', model)],
        'file',
        mp3_path.name,
        audio_bytes,
        'audio/mpeg',
    )
    headers = {
        'Authorization': 'Bearer ' + api_key,
        'Content-Type': content_type,
        'Accept': 'application/json',
    }
    with request(endpoint, method='POST', headers=headers, data=body, timeout=120) as res:
        if res.status in (401, 403):
            raise Problem('语音识别 API Key 无效或无权限，请在「账号与登录」中核对 Key。')
        if res.status == 429:
            raise Problem('语音识别请求过于频繁或账户额度不足，请稍后重试。')
        raw = res.read(4 * 1024 * 1024)
        if not (200 <= res.status < 300):
            raise Problem(f'语音识别服务返回 HTTP {res.status}，请检查接口地址、模型名称或网络状态。')
        try:
            payload = json.loads(raw.decode('utf-8', errors='replace'))
        except ValueError:
            raise Problem('语音识别服务未返回有效的 JSON 结果。') from None
        if isinstance(payload, dict) and isinstance(payload.get('text'), str):
            return _clean_asr_text(payload['text'])
        raise Problem('语音识别服务返回数据缺少文案字段。')


def extract_transcript(inspected: InspectedVideo, progress) -> dict:
    """Extract video transcript via native subtitle first, then lightweight temp audio + cloud ASR."""
    progress(18, '正在检查平台原生字幕…')
    sub_text, sub_lang = _try_fetch_native_subtitle(inspected, progress)
    if sub_text:
        label = f'平台原生字幕（{sub_lang} · 免下载秒提）' if sub_lang else '平台原生字幕（免下载秒提）'
        return {
            'text': sub_text,
            'source': 'subtitle',
            'sourceLabel': label,
            'description': inspected.description or '',
            'title': inspected.title or '',
            'platform': inspected.platform,
        }

    asr_cfg = creds.effective_asr_config()
    if not asr_cfg['api_key']:
        raise Problem('该视频没有自带字幕。请在右上角「账号与登录 → 语音转文案设置」填入 API Key 后再提取文案。')

    if not ffmpeg():
        raise Problem('缺少 FFmpeg，请点击页面上方「一键安装缺失工具」。')

    with tempfile.TemporaryDirectory(prefix='vdl-asr-') as tmp:
        segments, source_desc = _extract_light_mp3_segments(inspected, Path(tmp), progress)
        parts: list[str] = []
        total = len(segments)
        for idx, seg in enumerate(segments):
            pct = min(96, int(72 + 24 * idx / max(1, total)))
            tip = '正在进行语音识别转写…' if total == 1 else f'正在识别第 {idx + 1}/{total} 段音频…'
            progress(pct, tip)
            piece = _transcribe_mp3_file(seg, asr_cfg['api_base'], asr_cfg['api_key'], asr_cfg['model'])
            if piece:
                parts.append(piece)

    final_text = '\n'.join(parts).strip()
    if not final_text:
        raise Problem('未从该视频语音中识别出有效口播文案（可能仅为纯音乐或环境音）。')

    return {
        'text': final_text,
        'source': 'asr',
        'sourceLabel': f'语音识别转写（{source_desc} · 未存视频）',
        'description': inspected.description or '',
        'title': inspected.title or '',
        'platform': inspected.platform,
    }
