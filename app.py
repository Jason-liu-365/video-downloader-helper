"""Local loopback HTTP service for 视频下载不求人."""
from __future__ import annotations

import hashlib
import hmac
import http.server
import json
import os
import secrets
import subprocess
import sys
import threading
import urllib.parse as U
import webbrowser
from collections import OrderedDict

import sources as src

if src.VENV.is_dir() and str(src.VENV) not in sys.path:
    sys.path.insert(0, str(src.VENV))

import credentials as creds
import downloader as dl
import engines as eng
import transcriber as tr

def _build_instance_id() -> str:
    h = hashlib.sha256(str(src.ROOT).encode())
    for name in ('app.py', 'credentials.py', 'engines.py', 'sources.py', 'downloader.py', 'transcriber.py', 'index.html'):
        p = src.ROOT / name
        if p.is_file():
            st = p.stat()
            h.update(f'{name}:{st.st_size}:{st.st_mtime_ns};'.encode())
    return h.hexdigest()[:16]


KEY = secrets.token_hex(32)
ID = _build_instance_id()
LOCK = threading.RLock()
BATCH_CANCEL = threading.Event()
REC = src.STATE / 'port.txt'
INSPECT_CACHE: OrderedDict[str, eng.InspectedVideo] = OrderedDict()

ST = {
    'phase': 'idle',
    'taskType': '',
    'platform': '',
    'progress': 0,
    'message': '粘贴 1 条或多条视频链接，支持抖音、微信视频号、小红书、B站与 X。',
    'filename': '',
    'title': '',
    'folder': str(src.OUT),
    'preview': None,
    'transcript': None,
    'batch': None,
}


def initialize() -> None:
    for path in (src.OUT, src.STATE, src.CREDS):
        path.mkdir(parents=True, exist_ok=True)
    with LOCK:
        ST['folder'] = str(src.OUT)
        ST.update(eng.deps())


def state() -> dict:
    with LOCK:
        snapshot = dict(ST)
        batch = ST.get('batch')
        if isinstance(batch, dict):
            batch_copy = dict(batch)
            batch_copy['items'] = [dict(x) for x in batch.get('items', [])]
            snapshot['batch'] = batch_copy
    snapshot['deps'] = eng.deps()
    snapshot['config'] = creds.public_summary()
    snapshot['history'] = dl.load_history()
    snapshot['hasToken'] = snapshot['config']['hasWechatApiToken']
    snapshot['base'] = snapshot['config']['wechatApiBase']
    return snapshot


def progress(amount: int, msg: str) -> None:
    with LOCK:
        ST.update(progress=amount, message=msg)


def _store_inspected(item: eng.InspectedVideo) -> None:
    with LOCK:
        INSPECT_CACHE[item.inspect_id] = item
        INSPECT_CACHE.move_to_end(item.inspect_id)
        while len(INSPECT_CACHE) > 60:
            INSPECT_CACHE.popitem(last=False)


def _get_inspected(inspect_id: str) -> eng.InspectedVideo | None:
    with LOCK:
        return INSPECT_CACHE.get(inspect_id)


def _inspect_worker(platform: str, url: str) -> None:
    try:
        inspected = eng.inspect_video(platform, url, progress)
        _store_inspected(inspected)
        with LOCK:
            ST.update(
                phase='ready',
                taskType='inspect',
                platform=platform,
                progress=100,
                message='已提取视频信息，可选择下载清晰度或直接提取文案。',
                filename='',
                title=inspected.title,
                preview=inspected.to_public_dict(),
                transcript=None,
            )
        return
    except src.Problem as ex:
        reason = str(ex)
    except (TimeoutError, subprocess.TimeoutExpired):
        reason = '解析超时，请检查网络连接或链接有效性后重试。'
    except PermissionError:
        reason = '没有目录写入权限，请将程序放到桌面或 D 盘等可写文件夹中。'
    except (OSError, src.http.client.HTTPException):
        reason = '网络连接失败或目标站点暂时无法访问，请检查网络后重试。'
    except Exception:
        reason = '视频解析失败，请核对链接是否为公开单条视频，或点击「账号与登录」查看帮助。'
    with LOCK:
        ST.update(phase='error', message=reason, filename='', title='', progress=0)


def _format_worker_error(exc: Exception, mode: str = 'download') -> str:
    if isinstance(exc, src.Problem):
        return str(exc)
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return '处理超时，请检查网络连接或链接有效期后重试。'
    if isinstance(exc, PermissionError):
        return '没有目录写入权限或文件被占用，请检查目录权限后重试。'
    if isinstance(exc, (OSError, src.http.client.HTTPException)):
        return '网络连接失败或目标服务暂时无法访问，请检查网络后重试。'
    if mode == 'transcribe':
        return '文案提取失败，请检查链接是否有效或核对「账号与设置 → 语音转文案」配置。'
    return '处理失败，请核对链接是否为公开单条视频或稍后重试。'


def _batch_worker(batch_id: str, mode: str, raw_items: list[dict]) -> None:
    total = len(raw_items)
    mode_label = '批量提取文案' if mode == 'transcribe' else '批量下载视频'
    success = 0
    failed = 0
    cancelled_count = 0

    for idx, entry in enumerate(raw_items):
        with LOCK:
            batch = ST.get('batch')
            if not isinstance(batch, dict) or batch.get('id') != batch_id:
                return
            item = batch['items'][idx]

        if BATCH_CANCEL.is_set():
            with LOCK:
                batch = ST.get('batch')
                if isinstance(batch, dict) and batch.get('id') == batch_id:
                    for rest in range(idx, total):
                        if batch['items'][rest]['status'] == 'pending':
                            batch['items'][rest].update(status='cancelled', progress=0, message='已手动停止')
                            cancelled_count += 1
                    batch['cancelled'] = True
            break

        platform = entry['platform']
        url = entry['url']
        p_label = src.LABELS.get(platform, platform)
        with LOCK:
            batch = ST.get('batch')
            if isinstance(batch, dict) and batch.get('id') == batch_id:
                batch['currentIndex'] = idx
                batch['items'][idx].update(status='working', progress=5, message='正在解析视频信息…')
            ST.update(
                platform=platform,
                title=item.get('title') or url,
                progress=int(idx / max(1, total) * 100),
                message=f'{mode_label} · 第 {idx + 1}/{total} 条（{p_label}）：正在解析…',
            )

        def item_progress(pct: int, msg: str, _idx: int = idx, _label: str = p_label) -> None:
            clamped = max(0, min(100, int(pct or 0)))
            overall = int((_idx + clamped / 100.0) / max(1, total) * 100)
            with LOCK:
                b = ST.get('batch')
                if isinstance(b, dict) and b.get('id') == batch_id:
                    b['items'][_idx].update(progress=clamped, message=msg)
                ST.update(progress=min(99, overall), message=f'{mode_label} · 第 {_idx + 1}/{total} 条（{_label}）：{msg}')

        try:
            if platform == 'wechat_channels':
                cfg = creds.load_config()
                if not cfg['wechat_yuanbao_cookie'] and not cfg['wechat_api_base']:
                    raise src.Problem('视频号需先在「账号与设置」免费扫码登录一次腾讯元宝。')
            inspected = eng.inspect_video(platform, url, item_progress)
            _store_inspected(inspected)
            with LOCK:
                b = ST.get('batch')
                if isinstance(b, dict) and b.get('id') == batch_id and inspected.title:
                    b['items'][idx]['title'] = inspected.title

            if mode == 'transcribe':
                t_res = tr.extract_transcript(inspected, item_progress)
                with LOCK:
                    b = ST.get('batch')
                    if isinstance(b, dict) and b.get('id') == batch_id:
                        b['items'][idx].update(
                            status='done',
                            progress=100,
                            title=t_res.get('title') or inspected.title or url,
                            transcript=t_res['text'],
                            transcriptSource=t_res['source'],
                            transcriptLabel=t_res['sourceLabel'],
                            description=t_res.get('description') or '',
                            message=t_res['sourceLabel'],
                        )
            else:
                media = eng.media_for_quality(inspected, inspected.default_quality_id)
                d_res = dl.download_resolved(media, item_progress)
                with LOCK:
                    b = ST.get('batch')
                    if isinstance(b, dict) and b.get('id') == batch_id:
                        b['items'][idx].update(
                            status='done',
                            progress=100,
                            filename=d_res['filename'],
                            title=d_res.get('title') or inspected.title or d_res['filename'],
                            message='已保存到「下载视频」文件夹',
                        )
            success += 1
        except Exception as exc:
            failed += 1
            reason = _format_worker_error(exc, mode)
            with LOCK:
                b = ST.get('batch')
                if isinstance(b, dict) and b.get('id') == batch_id:
                    b['items'][idx].update(status='error', progress=0, message=reason)
        finally:
            with LOCK:
                b = ST.get('batch')
                if isinstance(b, dict) and b.get('id') == batch_id:
                    b['done'] = success + failed + cancelled_count
                    b['success'] = success
                    b['failed'] = failed
                    b['cancelledCount'] = cancelled_count

    with LOCK:
        b = ST.get('batch')
        if isinstance(b, dict) and b.get('id') == batch_id:
            b['running'] = False
            b['currentIndex'] = -1
            b['done'] = success + failed + cancelled_count
            b['success'] = success
            b['failed'] = failed
            b['cancelledCount'] = cancelled_count
            if cancelled_count:
                summary = f'{mode_label}已停止：成功 {success} 条，失败 {failed} 条，已停止 {cancelled_count} 条。'
            elif failed:
                summary = f'{mode_label}完成：成功 {success} 条，失败 {failed} 条（可点击「重试失败项」）。'
            else:
                summary = f'{mode_label}全部完成：共 {success} 条成功！'
        else:
            summary = f'{mode_label}已结束。'
        ST.update(
            phase='done',
            taskType='batch-' + mode,
            platform='',
            progress=100,
            message=summary,
            filename='',
            title='',
        )


def _transcribe_worker(inspected: eng.InspectedVideo | None, platform: str = '', url: str = '') -> None:
    try:
        target = inspected
        if target is None:
            target = eng.inspect_video(platform, url, progress)
            _store_inspected(target)
            with LOCK:
                ST.update(platform=platform, title=target.title, preview=target.to_public_dict())
        result = tr.extract_transcript(target, progress)
        with LOCK:
            ST.update(
                phase='done',
                taskType='transcribe',
                platform=target.platform,
                progress=100,
                message='文案已提取完成（未保存视频文件到电脑）。',
                filename='',
                title=target.title,
                transcript=result,
            )
        return
    except src.Problem as ex:
        reason = str(ex)
    except (TimeoutError, subprocess.TimeoutExpired):
        reason = '文案提取超时，请检查网络后重试。'
    except (OSError, src.http.client.HTTPException):
        reason = '网络连接失败或语音识别服务暂时不可用，请检查网络后重试。'
    except Exception:
        reason = '文案提取失败，请重试或检查「账号与登录」中的语音识别设置。'
    with LOCK:
        ST.update(phase='error', message=reason, filename='', title='', progress=0)


def _download_resolved_worker(inspected: eng.InspectedVideo, quality_id: str) -> None:
    try:
        media = eng.media_for_quality(inspected, quality_id)
        result = dl.download_resolved(media, progress)
        with LOCK:
            ST.update(
                phase='done',
                taskType='download',
                platform=inspected.platform,
                message='视频已保存到「下载视频」文件夹。',
                filename=result['filename'],
                title=result.get('title', ''),
                progress=100,
            )
        return
    except src.Problem as ex:
        reason = str(ex)
    except (TimeoutError, subprocess.TimeoutExpired):
        reason = '下载超时，请检查网络或重新提取链接后再试（平台直链通常有时效限制）。'
    except PermissionError:
        reason = '没有目录写入权限或文件正在被占用，请关闭占用程序后重试。'
    except (OSError, src.http.client.HTTPException):
        reason = '网络连接失败或本地读写异常，请检查网络与磁盘剩余空间。'
    except Exception:
        reason = '下载未完成，请重新点击「提取视频」刷新地址后再试。'
    with LOCK:
        ST.update(phase='error', message=reason, filename='', title='', progress=0)


def _download_worker(platform: str, url: str) -> None:
    try:
        result = dl.download(platform, url, progress)
        with LOCK:
            ST.update(
                phase='done',
                taskType='download',
                message='视频已保存到「下载视频」文件夹。',
                filename=result['filename'],
                title=result.get('title', ''),
                progress=100,
            )
        return
    except src.Problem as ex:
        reason = str(ex)
    except (TimeoutError, subprocess.TimeoutExpired):
        reason = '操作超时，请检查网络、工具或链接有效期后重试。'
    except PermissionError:
        reason = '没有目录写入权限或文件正在被占用，请将程序放到可写目录后重试。'
    except (OSError, src.http.client.HTTPException):
        reason = '网络连接失败或本地文件读写异常，请检查网络与磁盘空间。'
    except Exception:
        reason = '下载未完成，请核对链接是否有效，或查看《新手使用说明》。'
    with LOCK:
        ST.update(phase='error', message=reason, filename='', title='', progress=0)


def _login_worker(platform: str) -> None:
    label = src.LABELS.get(platform, platform)
    try:
        browser_exe, _ = eng.find_browser()
        if not browser_exe:
            raise src.Problem('未找到 Edge / Chrome / 内置浏览器，请先点击「环境与工具 → 一键安装缺失工具」。')
        if not eng.deps()['playwright']:
            raise src.Problem('缺少浏览器自动化引擎，请先点击「一键安装缺失工具」。')
        count = creds.run_browser_login(platform, browser_exe, progress)
        msg_extra = '微信视频号已就绪' if platform == 'wechat_channels' else f'{label}已登录（{count} 条凭据）'
        with LOCK:
            ST.update(
                phase='done',
                taskType='login',
                platform=platform,
                message=f'{msg_extra}，现在可以回去提取并下载视频了。',
                filename='',
                title='',
                progress=100,
            )
        return
    except (src.Problem, creds.CredentialError) as ex:
        reason = str(ex)
    except Exception:
        reason = f'{label}扫码登录窗口已中断或超时，请再试一次。'
    with LOCK:
        ST.update(phase='error', message=reason, filename='', title='', progress=0)


def _install_worker() -> None:
    try:
        dep_info = eng.install_missing_tools(progress)
        with LOCK:
            ST.update(
                phase='done',
                taskType='install',
                message='必要组件已安装完毕，现在可以正常使用了！' if dep_info.get('ready') else '部分组件安装完成，请在「环境与工具」查看状态。',
                filename='',
                title='',
                progress=100,
            )
        return
    except src.Problem as ex:
        reason = str(ex)
    except subprocess.TimeoutExpired:
        reason = '组件下载超时，请检查网络连接后重试。'
    except Exception:
        reason = '配套工具安装失败，请检查网络连接后重试。'
    with LOCK:
        ST.update(phase='error', message=reason, filename='', title='', progress=0)


def _resolve_output_file(filename: str):
    if not filename or any(sep in filename for sep in ('/', '\\', '..')):
        raise src.Problem('无效的文件名。')
    src.OUT.mkdir(parents=True, exist_ok=True)
    candidate = (src.OUT / filename).resolve()
    if candidate.parent != src.OUT.resolve() or not candidate.is_file():
        raise src.Problem('找不到该视频文件，可能已被移动或删除。')
    return candidate


def _open_folder(filename: str = '') -> None:
    src.OUT.mkdir(parents=True, exist_ok=True)
    target = _resolve_output_file(filename) if filename else src.OUT
    if os.name == 'nt':
        if target != src.OUT:
            subprocess.Popen(['explorer', '/select,', str(target)])
        else:
            os.startfile(str(src.OUT))  # type: ignore[attr-defined]


def _open_file(filename: str) -> None:
    target = _resolve_output_file(filename)
    if os.name == 'nt':
        os.startfile(str(target))  # type: ignore[attr-defined]


def _delete_file(filename: str) -> None:
    target = _resolve_output_file(filename)
    target.unlink(missing_ok=True)
    dl.remove_history(filename)
    with LOCK:
        if ST.get('filename') == filename:
            ST.update(filename='', title='', phase='idle', progress=0, message='已删除所选视频文件。')


def _save_settings(data: dict) -> None:
    patch: dict[str, str] = {}

    if 'wechatYuanbaoCookie' in data:
        yb = data.get('wechatYuanbaoCookie')
        if not isinstance(yb, str) or len(yb) > 65536:
            raise src.Problem('腾讯元宝 Cookie 格式或长度不正确。')
        if yb.strip():
            patch['wechat_yuanbao_cookie'] = yb.strip()
    if data.get('clearYuanbaoCookie'):
        patch['wechat_yuanbao_cookie'] = ''

    if 'base' in data or 'wechatApiBase' in data:
        raw_base = data.get('wechatApiBase') if 'wechatApiBase' in data else data.get('base')
        if not isinstance(raw_base, str):
            raise src.Problem('解析服务地址格式不正确。')
        new_base = src.base_url(raw_base)
        patch['wechat_api_base'] = new_base
        old_base = creds.load_config()['wechat_api_base']
        if not new_base or new_base != old_base:
            patch['wechat_api_token'] = ''

    raw_token = data.get('wechatApiToken') if 'wechatApiToken' in data else data.get('token', '')
    if raw_token is not None:
        if not isinstance(raw_token, str):
            raise src.Problem('密钥 Token 格式不正确。')
        tok = raw_token.strip()
        effective_base = patch.get('wechat_api_base', creds.load_config()['wechat_api_base'])
        if tok:
            if not effective_base or len(tok) > 4096 or not src.re.fullmatch(r'[!-~]+', tok):
                raise src.Problem('请输入有效的 HTTPS 服务地址及密钥，不要填 Bearer 前缀。')
            patch['wechat_api_token'] = tok
    if data.get('clearToken') or data.get('clearWechatApiToken'):
        patch['wechat_api_token'] = ''

    if 'bilibiliCookie' in data:
        bili = data.get('bilibiliCookie')
        if not isinstance(bili, str) or len(bili) > 65536:
            raise src.Problem('B 站 Cookie 格式或长度不正确。')
        if bili.strip():
            creds.parse_cookie_input(bili, '.bilibili.com')
            patch['bilibili_cookie'] = bili.strip()
    if data.get('clearBilibiliCookie'):
        patch['bilibili_cookie'] = ''

    if 'asrApiBase' in data:
        raw_asr_base = data.get('asrApiBase')
        if not isinstance(raw_asr_base, str):
            raise src.Problem('语音识别服务地址格式不正确。')
        cleaned_base = src.base_url(raw_asr_base)
        patch['asr_api_base'] = '' if (not cleaned_base or cleaned_base == creds.DEFAULT_ASR_API_BASE) else cleaned_base
    if 'asrModel' in data:
        raw_model = data.get('asrModel')
        if not isinstance(raw_model, str) or len(raw_model) > 128:
            raise src.Problem('语音识别模型名称格式不正确。')
        cleaned_model = raw_model.strip()
        patch['asr_model'] = '' if (not cleaned_model or cleaned_model == creds.DEFAULT_ASR_MODEL) else cleaned_model
    if 'asrApiKey' in data and data.get('asrApiKey') is not None:
        raw_asr_key = data.get('asrApiKey')
        if not isinstance(raw_asr_key, str):
            raise src.Problem('语音识别 API Key 格式不正确。')
        asr_key = raw_asr_key.strip()
        if asr_key:
            if len(asr_key) > 512 or not src.re.fullmatch(r'[!-~]+', asr_key):
                raise src.Problem('请输入有效的语音识别 API Key，不要包含空格或换行。')
            patch['asr_api_key'] = asr_key
    if data.get('clearAsrApiKey'):
        patch['asr_api_key'] = ''

    if patch:
        creds.save_config(patch)

    for platform, field_key, clear_key in (
        ('douyin', 'douyinCookie', 'clearDouyinCookie'),
        ('xiaohongshu', 'xiaohongshuCookie', 'clearXhsCookie'),
        ('x', 'xCookie', 'clearXCookie'),
    ):
        if data.get(clear_key):
            creds.clear_platform_cookie(platform)
        elif isinstance(data.get(field_key), str) and data[field_key].strip():
            creds.save_platform_cookie(platform, data[field_key])


def launch(kind: str, data: dict) -> None:
    if kind in ('open-folder', 'open-file', 'delete-file'):
        fname = data.get('filename', '')
        if not isinstance(fname, str):
            raise src.Problem('文件名格式不正确。')
        fname = fname.strip()
        if kind == 'open-folder':
            _open_folder(fname)
        elif kind == 'open-file':
            _open_file(fname)
        else:
            _delete_file(fname)
        return

    with LOCK:
        if kind == 'settings':
            try:
                _save_settings(data)
            except creds.CredentialError as exc:
                raise src.Problem(str(exc)) from None
            return

        if kind == 'batch-cancel':
            BATCH_CANCEL.set()
            b = ST.get('batch')
            if isinstance(b, dict) and b.get('running'):
                b['cancelled'] = True
                ST['message'] = '正在停止剩余任务，等待当前条目收尾…'
            return

        if ST['phase'] == 'working':
            raise src.Problem('当前已有任务正在进行，请等待完成后再操作。')

        if kind == 'batch-clear':
            ST['batch'] = None
            if str(ST.get('taskType') or '').startswith('batch-'):
                ST.update(phase='idle', taskType='', progress=0, message='粘贴 1 条或多条视频链接，支持抖音、微信视频号、小红书、B站与 X。', filename='', title='')
            return

        if kind == 'batch-start':
            mode = str(data.get('mode') or 'download').strip()
            if mode not in ('download', 'transcribe'):
                raise src.Problem('不支持的批量操作模式。')
            raw_items_in = data.get('items')
            if isinstance(raw_items_in, list):
                parsed_items = []
                seen = set()
                for entry in raw_items_in:
                    u = str((entry or {}).get('url') or '').strip() if isinstance(entry, dict) else str(entry or '').strip()
                    if not u:
                        continue
                    try:
                        p = src.classify(u)
                        norm = src.normalize(p, u)
                    except src.Problem:
                        continue
                    if (p, norm) in seen:
                        continue
                    seen.add((p, norm))
                    parsed_items.append({'platform': p, 'platformLabel': src.LABELS.get(p, p), 'url': u, 'normalized': norm})
                if not parsed_items:
                    raise src.Problem('没有可重试的有效链接。')
                if len(parsed_items) > 30:
                    raise src.Problem('单次批量最多支持 30 条视频链接。')
            else:
                parsed_items = src.parse_many(data.get('text', ''))

            BATCH_CANCEL.clear()
            batch_id = secrets.token_hex(6)
            batch_state = {
                'id': batch_id,
                'mode': mode,
                'running': True,
                'cancelled': False,
                'total': len(parsed_items),
                'done': 0,
                'success': 0,
                'failed': 0,
                'cancelledCount': 0,
                'currentIndex': 0,
                'items': [
                    {
                        'index': i,
                        'platform': it['platform'],
                        'platformLabel': it['platformLabel'],
                        'url': it['url'],
                        'title': '',
                        'status': 'pending',
                        'progress': 0,
                        'message': '等待处理',
                        'filename': '',
                        'transcript': '',
                        'transcriptSource': '',
                        'transcriptLabel': '',
                        'description': '',
                    }
                    for i, it in enumerate(parsed_items)
                ],
            }
            mode_label = '批量提取文案' if mode == 'transcribe' else '批量下载视频'
            ST.update(
                phase='working',
                taskType='batch-' + mode,
                platform='',
                progress=2,
                message=f'准备开始{mode_label}（共 {len(parsed_items)} 条）…',
                filename='',
                title='',
                preview=None,
                transcript=None,
                batch=batch_state,
            )
            threading.Thread(target=_batch_worker, args=(batch_id, mode, parsed_items), daemon=True).start()
            return

        if kind == 'install-tools':
            ST.update(phase='working', taskType='install', platform='', progress=5, message='准备安装必要下载工具…', filename='', title='')
            threading.Thread(target=_install_worker, daemon=True).start()
            return

        if kind == 'browser-login':
            platform = str(data.get('platform') or '').strip()
            if platform not in creds.LOGIN_URLS:
                raise src.Problem('不支持该平台的弹窗扫码登录。')
            ST.update(phase='working', taskType='login', platform=platform, progress=5, message='正在打开登录窗口…', filename='', title='')
            threading.Thread(target=_login_worker, args=(platform,), daemon=True).start()
            return

        if kind == 'inspect':
            platform, url = src.parse(data.get('text', ''))
            src.normalize(platform, url)
            if platform == 'wechat_channels':
                cfg = creds.load_config()
                if not cfg['wechat_yuanbao_cookie'] and not cfg['wechat_api_base']:
                    raise src.Problem('微信视频号需要先点右上角「账号与登录」免费扫码登录一次腾讯元宝。')
            ST.update(phase='working', taskType='inspect', platform=platform, progress=5, message='正在识别视频信息与清晰度…', filename='', title='', preview=None, transcript=None)
            threading.Thread(target=_inspect_worker, args=(platform, url), daemon=True).start()
            return

        if kind == 'transcribe':
            inspect_id = str(data.get('inspectId') or '').strip()
            if inspect_id:
                inspected = _get_inspected(inspect_id)
                if inspected is None:
                    raise src.Problem('视频解析结果已过期，请重新点击「提取视频」。')
                ST.update(
                    phase='working',
                    taskType='transcribe',
                    platform=inspected.platform,
                    progress=8,
                    message='准备提取视频文案…',
                    filename='',
                    title=inspected.title,
                    transcript=None,
                )
                threading.Thread(target=_transcribe_worker, args=(inspected,), daemon=True).start()
                return
            platform, url = src.parse(data.get('text', ''))
            src.normalize(platform, url)
            if platform == 'wechat_channels':
                cfg = creds.load_config()
                if not cfg['wechat_yuanbao_cookie'] and not cfg['wechat_api_base']:
                    raise src.Problem('微信视频号需要先点右上角「账号与登录」免费扫码登录一次腾讯元宝。')
            ST.update(phase='working', taskType='transcribe', platform=platform, progress=5, message='准备解析链接并提取文案…', filename='', title='', preview=None, transcript=None)
            threading.Thread(target=_transcribe_worker, args=(None, platform, url), daemon=True).start()
            return

        if kind == 'download':
            inspect_id = str(data.get('inspectId') or '').strip()
            quality_id = str(data.get('qualityId') or '').strip()
            inspected = _get_inspected(inspect_id)
            if inspected is None:
                raise src.Problem('视频解析结果已过期，请重新点击「提取视频」。')
            ST.update(
                phase='working',
                taskType='download',
                platform=inspected.platform,
                progress=8,
                message='准备开始下载所选清晰度…',
                filename='',
                title=inspected.title,
            )
            threading.Thread(target=_download_resolved_worker, args=(inspected, quality_id), daemon=True).start()
            return

        if kind == 'start':
            platform, url = src.parse(data.get('text', ''))
            src.normalize(platform, url)
            if platform == 'wechat_channels':
                cfg = creds.load_config()
                if not cfg['wechat_yuanbao_cookie'] and not cfg['wechat_api_base']:
                    raise src.Problem('微信视频号需要先点右上角「账号与登录」免费扫码登录一次腾讯元宝。')
            ST.update(phase='working', taskType='download', platform=platform, progress=2, message='准备解析链接…', filename='', title='')
            threading.Thread(target=_download_worker, args=(platform, url), daemon=True).start()
            return

        raise src.Problem('无法识别操作。')


def _fetch_cover_bytes(inspect_id: str) -> tuple[bytes, str] | None:
    inspected = _get_inspected(inspect_id)
    if not inspected:
        return None
    candidates = [u for u in (inspected.cover_candidates or [inspected.cover_url]) if u]
    if not candidates:
        return None
    referer = inspected.referer or src.HOSTS.get(inspected.platform, '')
    for base_url in candidates:
        url = base_url
        try:
            for _ in range(4):
                src.validate(url, allow_custom_port=True)
                hdrs = {'User-Agent': src.UA, 'Accept': 'image/*,*/*'}
                if referer:
                    hdrs['Referer'] = referer
                with src.request(url, headers=hdrs, allow_custom_port=True, use_proxy=(inspected.platform == 'x')) as res:
                    if res.status in src.REDIRECT and res.getheader('Location'):
                        url = U.urljoin(url, res.getheader('Location'))
                        continue
                    if res.status != 200:
                        break
                    ctype = (res.getheader('Content-Type') or 'image/jpeg').split(';')[0].strip().lower()
                    if not ctype.startswith('image/'):
                        break
                    raw = res.read(5_000_001)
                    if not raw or len(raw) > 5_000_000:
                        break
                    return raw, ctype
        except Exception:
            continue
    return None


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status: int, body, ctype: str = 'application/json; charset=utf-8') -> None:
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header(
            'Content-Security-Policy',
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def permitted(self) -> bool:
        host = '127.0.0.1:' + str(self.server.server_port)
        if self.headers.get('Host') != host or self.headers.get('Origin', 'http://' + host) != 'http://' + host:
            return False
        if self.command == 'GET' and (self.path in ('/', '/status') or self.path.startswith('/api/cover/')):
            return True
        return hmac.compare_digest(self.headers.get('X-Local-Token', '').encode(), KEY.encode())

    def do_GET(self) -> None:
        if not self.permitted():
            return self.respond(403, {'ok': False, 'error': '请重新打开本机页面。'})
        if self.path == '/':
            page = (src.ROOT / 'index.html').read_text('utf-8-sig').replace('__LOCAL_TOKEN__', KEY)
            return self.respond(200, page.encode('utf-8'), 'text/html; charset=utf-8')
        if self.path == '/status':
            return self.respond(200, {'id': ID})
        if self.path == '/api/state':
            return self.respond(200, {'ok': True, 'state': state()})
        if self.path == '/api/yuanbao-cookie':
            return self.respond(200, {'ok': True, 'cookie': creds.load_config()['wechat_yuanbao_cookie']})
        if self.path.startswith('/api/cover/'):
            inspect_id = self.path[len('/api/cover/'):].split('?', 1)[0]
            if not inspect_id or not src.re.fullmatch(r'[0-9a-f]{8,32}', inspect_id):
                return self.respond(404, {'ok': False, 'error': '封面不存在。'})
            try:
                fetched = _fetch_cover_bytes(inspect_id)
                if not fetched:
                    return self.respond(404, {'ok': False, 'error': '暂无封面。'})
                raw, ctype = fetched
                return self.respond(200, raw, ctype)
            except Exception:
                return self.respond(404, {'ok': False, 'error': '封面加载失败。'})
        self.respond(404, {'ok': False, 'error': '未找到页面。'})

    def do_POST(self) -> None:
        if not self.permitted():
            try:
                remaining = int(self.headers.get('Content-Length', '0'))
                if 0 < remaining <= 512000:
                    self.connection.settimeout(1)
                    self.rfile.read(remaining)
            except (OSError, ValueError):
                pass
            return self.respond(403, {'ok': False, 'error': '本机页面已过期，请刷新。'})
        if not self.path.startswith('/api/'):
            return self.respond(404, {'ok': False, 'error': '未找到操作。'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 1 <= size <= 512000 or self.headers.get_content_type() != 'application/json':
                raise ValueError
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError
            launch(self.path[5:], data)
        except src.Problem as exc:
            return self.respond(400, {'ok': False, 'error': str(exc)})
        except (ValueError, RecursionError):
            return self.respond(400, {'ok': False, 'error': '请求内容或长度有误。'})
        except Exception:
            return self.respond(500, {'ok': False, 'error': '操作失败，请检查文件权限。'})
        self.respond(200, {'ok': True, 'state': state()})


def previous() -> int | None:
    try:
        port = int(REC.read_text('ascii'))
        if not 1024 <= port <= 65535:
            return None
        c = src.http.client.HTTPConnection('127.0.0.1', port, timeout=1)
        c.request('GET', '/status')
        with c.getresponse() as r:
            if r.status == 200 and json.loads(r.read(256)).get('id') == ID:
                return port
    except Exception:
        pass
    return None


def _cli_ensure_deps() -> int:
    dep_info = eng.deps()
    if dep_info['ready']:
        return 0
    print('==================================================', flush=True)
    print('首次运行检测：正在自动安装 3 个必要视频下载工具', flush=True)
    print('预计下载约 70 MB（走国内高速镜像，无需翻墙）…', flush=True)
    print('==================================================', flush=True)
    try:
        eng.install_missing_tools(lambda _pct, msg: print('-> ' + msg, flush=True))
        print('必要工具安装成功，正在启动网页…', flush=True)
        return 0
    except Exception as exc:
        print(f'自动安装暂未成功：{exc}', flush=True)
        print('将继续打开网页，你也可以在网页右上角「环境与工具」点击重试。', flush=True)
        return 1


def main() -> int:
    if not (src.ROOT / 'index.html').is_file():
        print('缺少 index.html，请先将整个压缩包完整解压后再运行。')
        return 2
    initialize()
    if '--ensure-deps' in sys.argv:
        return _cli_ensure_deps()
    dep_info = eng.deps()
    if '--check' in sys.argv:
        print(json.dumps(dep_info, ensure_ascii=False))
        return 0
    if not dep_info['ready']:
        print('检测到缺少配套工具：' + '、'.join(dep_info['missing']) + '。打开网页后可点击「一键安装缺失工具」。', flush=True)
    port = previous()
    server = None
    if not port:
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        port = server.server_port
        REC.write_text(str(port), 'ascii')
    url = f'http://127.0.0.1:{port}/'
    print('视频下载不求人 已启动：' + url, flush=True)
    if '--no-open' not in sys.argv:
        try:
            webbrowser.open(url, new=2)
        except Exception:
            pass
    if server:
        print('使用期间请保持此窗口开启；关闭此窗口将停止本地下载服务。', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            if REC.is_file() and REC.read_text('ascii') == str(port):
                REC.unlink(missing_ok=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
