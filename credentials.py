"""Local credential storage, cookie normalization, and one-click browser QR login."""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CREDS_DIR = ROOT / 'credentials'
STATE_DIR = ROOT / '.local'
CONFIG_FILE = STATE_DIR / 'config.json'
PROFILES_DIR = STATE_DIR / 'profiles'

PLATFORM_DOMAINS = {
    'douyin': '.douyin.com',
    'xiaohongshu': '.xiaohongshu.com',
    'bilibili': '.bilibili.com',
    'wechat_channels': '.yuanbao.tencent.com',
    'x': '.x.com',
}

LOGIN_URLS = {
    'douyin': 'https://www.douyin.com/',
    'xiaohongshu': 'https://www.xiaohongshu.com/explore',
    'bilibili': 'https://www.bilibili.com/',
    'wechat_channels': 'https://yuanbao.tencent.com/',
    'x': 'https://x.com/i/flow/login',
}

LOGIN_GUIDE_TEXT = {
    'douyin': '请在弹出的浏览器窗口中扫码登录抖音；登录完成后会自动保存。',
    'xiaohongshu': '请在弹出的浏览器窗口中扫码登录小红书；登录完成后会自动保存。',
    'bilibili': '请在弹出的浏览器窗口中扫码登录哔哩哔哩；登录完成后会自动保存。',
    'wechat_channels': '请在弹出窗口中用微信扫码登录腾讯元宝；如未自动识别，登录成功后直接关闭窗口也会自动保存。',
    'x': '请在弹出的浏览器窗口中登录 X（Twitter）；登录完成后会自动保存。',
}

DEFAULT_ASR_API_BASE = 'https://api.siliconflow.cn/v1'
DEFAULT_ASR_MODEL = 'FunAudioLLM/SenseVoiceSmall'

DEFAULT_CONFIG = {
    'wechat_yuanbao_cookie': '',
    'wechat_api_base': '',
    'wechat_api_token': '',
    'bilibili_cookie': '',
    'asr_api_key': '',
    'asr_api_base': '',
    'asr_model': '',
}


class CredentialError(ValueError):
    """Raised when cookie or credential input is invalid."""


def _ensure_dirs() -> None:
    CREDS_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)


def _strip_wrapping_quotes(value: str | None) -> str:
    text = (value or '').strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    return text


def load_config() -> dict:
    """Load persisted local settings from .local/config.json."""
    _ensure_dirs()
    data = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.is_file():
        try:
            raw = json.loads(CONFIG_FILE.read_text('utf-8'))
            if isinstance(raw, dict):
                for key in DEFAULT_CONFIG:
                    val = raw.get(key, '')
                    data[key] = _strip_wrapping_quotes(str(val)) if val is not None else ''
        except Exception:
            pass
    legacy = STATE_DIR / 'settings.json'
    if not data['wechat_api_base'] and legacy.is_file():
        try:
            raw_legacy = json.loads(legacy.read_text('utf-8'))
            if isinstance(raw_legacy, dict) and isinstance(raw_legacy.get('base'), str):
                data['wechat_api_base'] = raw_legacy['base'].strip().rstrip('/')
        except Exception:
            pass
    return data


def save_config(patch: dict) -> dict:
    """Atomically merge and persist config values to .local/config.json."""
    _ensure_dirs()
    current = load_config()
    for key in DEFAULT_CONFIG:
        if key in patch:
            val = patch[key]
            current[key] = _strip_wrapping_quotes(str(val)) if val is not None else ''
    tmp = CONFIG_FILE.with_suffix('.part')
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), 'utf-8')
    tmp.replace(CONFIG_FILE)
    return current


def _cookie_file(platform: str) -> Path:
    return CREDS_DIR / f'{platform}_cookie.json'


def load_platform_storage_state(platform: str) -> dict | None:
    """Load browser storage state dict for douyin or xiaohongshu if present."""
    path = _cookie_file(platform)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text('utf-8'))
        if isinstance(data, dict) and isinstance(data.get('cookies'), list) and data['cookies']:
            return data
    except Exception:
        pass
    return None


def _count_cookies(platform: str) -> int:
    state = load_platform_storage_state(platform)
    return len(state.get('cookies', [])) if state else 0


def effective_asr_config() -> dict:
    """Return effective ASR endpoint settings with defaults applied."""
    cfg = load_config()
    return {
        'api_key': cfg['asr_api_key'],
        'api_base': cfg['asr_api_base'] or DEFAULT_ASR_API_BASE,
        'model': cfg['asr_model'] or DEFAULT_ASR_MODEL,
    }


def public_summary() -> dict:
    """Return masked config summary safe to expose to the local UI."""
    cfg = load_config()
    dy_count = _count_cookies('douyin')
    xhs_count = _count_cookies('xiaohongshu')
    x_count = _count_cookies('x')
    return {
        'hasYuanbaoCookie': bool(cfg['wechat_yuanbao_cookie']),
        'wechatApiBase': cfg['wechat_api_base'],
        'hasWechatApiToken': bool(cfg['wechat_api_token']),
        'hasDouyinCookie': dy_count > 0,
        'douyinCookieCount': dy_count,
        'hasXhsCookie': xhs_count > 0,
        'xhsCookieCount': xhs_count,
        'hasXCookie': x_count > 0,
        'xCookieCount': x_count,
        'hasBilibiliCookie': bool(cfg['bilibili_cookie']),
        'hasAsrApiKey': bool(cfg['asr_api_key']),
        'asrApiBase': cfg['asr_api_base'] or DEFAULT_ASR_API_BASE,
        'asrModel': cfg['asr_model'] or DEFAULT_ASR_MODEL,
    }


def _normalize_cookie_entry(entry: dict, default_domain: str) -> dict | None:
    name = str(entry.get('name') or '').strip()
    if not name:
        return None
    value = str(entry.get('value') or '')
    domain = str(entry.get('domain') or default_domain).strip() or default_domain
    if not domain.startswith('.') and '.' in domain and domain.count('.') == 1:
        domain = '.' + domain
    path = str(entry.get('path') or '/').strip() or '/'
    normalized = {
        'name': name,
        'value': value,
        'domain': domain,
        'path': path,
        'httpOnly': bool(entry.get('httpOnly', False)),
        'secure': bool(entry.get('secure', False)),
    }
    expires = entry.get('expires') or entry.get('expirationDate')
    if isinstance(expires, (int, float)) and expires > 0:
        normalized['expires'] = float(expires)
    same_site = entry.get('sameSite')
    if isinstance(same_site, str):
        mapping = {'strict': 'Strict', 'lax': 'Lax', 'none': 'None', 'no_restriction': 'None'}
        mapped = mapping.get(same_site.lower())
        if mapped:
            normalized['sameSite'] = mapped
    return normalized


def parse_cookie_input(raw_text: str, default_domain: str) -> dict:
    """Normalize JSON cookie state, cookie list JSON, or Cookie header string."""
    text = _strip_wrapping_quotes(raw_text)
    if not text:
        raise CredentialError('Cookie 内容不能为空。')

    origins = []
    cookies: list[dict] = []

    if text.startswith('{') or text.startswith('['):
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise CredentialError('Cookie JSON 格式不正确，请检查是否完整复制。') from exc
        if isinstance(parsed, dict):
            raw_list = parsed.get('cookies')
            if not isinstance(raw_list, list):
                raise CredentialError('JSON 对象中缺少 cookies 列表字段。')
            if isinstance(parsed.get('origins'), list):
                origins = parsed['origins']
        elif isinstance(parsed, list):
            raw_list = parsed
        else:
            raise CredentialError('不支持的 Cookie JSON 结构。')
        for item in raw_list:
            if isinstance(item, dict):
                cleaned = _normalize_cookie_entry(item, default_domain)
                if cleaned:
                    cookies.append(cleaned)
    else:
        if text.lower().startswith('cookie:'):
            text = text[7:].strip()
        for part in text.split(';'):
            part = part.strip()
            if not part or '=' not in part:
                continue
            name, value = part.split('=', 1)
            name = name.strip()
            if name:
                cookies.append({
                    'name': name,
                    'value': value.strip(),
                    'domain': default_domain,
                    'path': '/',
                    'httpOnly': False,
                    'secure': True,
                })

    if not cookies:
        raise CredentialError('未从输入内容中识别到有效的 Cookie 条目。')

    return {'cookies': cookies, 'origins': origins}


def save_platform_cookie(platform: str, raw_text: str) -> int:
    """Parse and persist platform cookies into credentials/{platform}_cookie.json."""
    if platform not in ('douyin', 'xiaohongshu', 'x'):
        raise CredentialError('不支持该平台的 Cookie 文件保存。')
    _ensure_dirs()
    state = parse_cookie_input(raw_text, PLATFORM_DOMAINS[platform])
    target = _cookie_file(platform)
    tmp = target.with_suffix('.part')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), 'utf-8')
    tmp.replace(target)
    return len(state['cookies'])


def clear_platform_cookie(platform: str) -> None:
    """Remove saved Cookie and local login profile for the given platform."""
    if platform == 'bilibili':
        save_config({'bilibili_cookie': ''})
    elif platform == 'wechat_channels':
        save_config({'wechat_yuanbao_cookie': ''})
    else:
        path = _cookie_file(platform)
        if path.exists():
            path.unlink(missing_ok=True)
    profile = PROFILES_DIR / platform
    if profile.exists():
        shutil.rmtree(profile, ignore_errors=True)


def export_netscape_cookies(platform: str, dest: Path) -> Path | None:
    """Write a temporary Netscape cookies.txt for yt-dlp; returns None if unconfigured."""
    cookies: list[dict] = []
    if platform == 'bilibili':
        raw = load_config()['bilibili_cookie']
        if not raw:
            return None
        state = parse_cookie_input(raw, PLATFORM_DOMAINS['bilibili'])
        cookies = state['cookies']
    elif platform in ('douyin', 'xiaohongshu', 'x'):
        state = load_platform_storage_state(platform)
        if not state:
            return None
        cookies = state.get('cookies') or []
    else:
        return None

    if not cookies:
        return None

    lines = ['# Netscape HTTP Cookie File']
    default_exp = int(time.time()) + 86400 * 365
    for c in cookies:
        domain = str(c.get('domain') or PLATFORM_DOMAINS.get(platform, '')).strip()
        if not domain:
            continue
        include_sub = 'TRUE' if domain.startswith('.') else 'FALSE'
        path = str(c.get('path') or '/')
        secure = 'TRUE' if c.get('secure') else 'FALSE'
        exp = c.get('expires')
        expiry = str(int(exp)) if isinstance(exp, (int, float)) and exp > 0 else str(default_exp)
        name = str(c.get('name') or '').replace('\t', ' ').replace('\n', '')
        val = str(c.get('value') or '').replace('\t', ' ').replace('\n', '')
        if not name:
            continue
        lines.append(f'{domain}\t{include_sub}\t{path}\t{secure}\t{expiry}\t{name}\t{val}')

    if len(lines) == 1:
        return None
    dest.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return dest


def _cookies_for_host(cookies: list[dict], target_host: str) -> list[dict]:
    host = target_host.lower().lstrip('.')
    result = []
    for c in cookies:
        if not isinstance(c, dict):
            continue
        dom = str(c.get('domain') or '').lower().lstrip('.')
        name = str(c.get('name') or '').strip()
        val = str(c.get('value') or '')
        if not (name and val and dom):
            continue
        if host == dom or host.endswith('.' + dom):
            result.append(c)
    return result


def _cookies_to_header(cookies: list[dict]) -> str:
    dedup: dict[str, str] = {}
    for c in cookies:
        name = str(c.get('name') or '').strip()
        val = str(c.get('value') or '').strip()
        if name:
            dedup[name] = val
    return '; '.join(f'{k}={v}' for k, v in dedup.items())


def _has_required_login_cookies(platform: str, cookies: list[dict], *, on_close: bool = False) -> bool:
    names = {c.get('name') for c in cookies if isinstance(c, dict) and c.get('name') and c.get('value')}
    if platform == 'douyin':
        return bool(names & {'sessionid', 'sessionid_ss'})
    if platform == 'xiaohongshu':
        return {'a1', 'web_session'}.issubset(names)
    if platform == 'bilibili':
        return 'SESSDATA' in names
    if platform == 'x':
        return 'auth_token' in names
    if platform == 'wechat_channels':
        yb_cookies = _cookies_for_host(cookies, 'yuanbao.tencent.com')
        yb_names = {c.get('name') for c in yb_cookies}
        return bool({'hy_token', 'hy_user', 'p_skey', 'openid', 'access_token'} & yb_names)
    return bool(names)


async def _async_browser_login(platform: str, browser_exe: str, progress_cb) -> int:
    from playwright.async_api import async_playwright

    _ensure_dirs()
    profile_dir = PROFILES_DIR / platform
    profile_dir.mkdir(parents=True, exist_ok=True)
    target_url = LOGIN_URLS[platform]

    async with async_playwright() as pw:
        launch_kwargs = {
            'user_data_dir': str(profile_dir),
            'headless': False,
            'no_viewport': True,
            'ignore_default_args': ['--enable-automation'],
            'args': [
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-blink-features=AutomationControlled',
                '--window-size=1280,860',
            ],
        }
        if browser_exe:
            launch_kwargs['executable_path'] = browser_exe
        if platform == 'x':
            import sources as _src
            proxy_url = _src.system_http_proxy()
            if proxy_url:
                launch_kwargs['proxy'] = {'server': proxy_url}

        progress_cb(10, '正在打开独立登录窗口，请稍候…')
        context = await pw.chromium.launch_persistent_context(**launch_kwargs)
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(target_url, wait_until='domcontentloaded', timeout=25000)
            progress_cb(25, LOGIN_GUIDE_TEXT[platform])

            deadline = time.monotonic() + 240
            last_cookies: list[dict] = []
            logged_in = False

            while time.monotonic() < deadline:
                await asyncio.sleep(1.0)
                if page.is_closed():
                    break
                try:
                    # Query cookies via CDP only; never call storage_state() inside the polling loop
                    # because storage_state() opens/closes background pages for localStorage and flashes tabs.
                    cur_cookies = await context.cookies([target_url]) if platform in ('wechat_channels', 'bilibili') else await context.cookies()
                    last_cookies = cur_cookies
                    if _has_required_login_cookies(platform, cur_cookies, on_close=False):
                        await asyncio.sleep(2.0)
                        try:
                            cur_cookies = await context.cookies([target_url]) if platform in ('wechat_channels', 'bilibili') else await context.cookies()
                            last_cookies = cur_cookies
                        except Exception:
                            pass
                        logged_in = True
                        break
                except Exception:
                    break

            if not logged_in:
                try:
                    cur_cookies = await context.cookies([target_url]) if platform in ('wechat_channels', 'bilibili') else await context.cookies()
                    last_cookies = cur_cookies
                except Exception:
                    cur_cookies = last_cookies
                if cur_cookies and _has_required_login_cookies(platform, cur_cookies, on_close=True):
                    logged_in = True

            if not logged_in:
                raise CredentialError('未检测到完整登录状态（可能尚未扫码完成或窗口关闭太早），请重试。')

            if platform == 'bilibili':
                bili_cookies = last_cookies or _cookies_for_host(await context.cookies(), 'www.bilibili.com')
                header = _cookies_to_header(bili_cookies)
                if not header:
                    raise CredentialError('未能读取到哔哩哔哩登录 Cookie，请重试。')
                save_config({'bilibili_cookie': header})
                return len(bili_cookies)

            if platform == 'wechat_channels':
                yb_cookies = last_cookies or _cookies_for_host(await context.cookies(), 'yuanbao.tencent.com')
                header = _cookies_to_header(yb_cookies)
                if not header:
                    raise CredentialError('未能读取到腾讯元宝登录 Cookie，请确认已在弹出窗口中扫码登录成功。')
                save_config({'wechat_yuanbao_cookie': header})
                return len(yb_cookies)

            saved_state = await context.storage_state()
            target = _cookie_file(platform)
            tmp = target.with_suffix('.part')
            tmp.write_text(json.dumps(saved_state, ensure_ascii=False, indent=2), 'utf-8')
            tmp.replace(target)
            return len(saved_state.get('cookies') or [])
        finally:
            try:
                await asyncio.wait_for(context.close(), timeout=6)
            except Exception:
                pass


def run_browser_login(platform: str, browser_exe: str, progress_cb) -> int:
    """Launch an isolated visible browser for interactive QR login and persist credentials."""
    if platform not in LOGIN_URLS:
        raise CredentialError('不支持该平台的弹窗扫码登录。')
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    return asyncio.run(_async_browser_login(platform, browser_exe, progress_cb))
