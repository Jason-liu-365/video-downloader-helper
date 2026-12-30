"""Create a clean, portable, privacy-safe Windows ZIP package for end users."""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT_ZIP = ROOT.parent / '视频下载不求人-Windows免安装版.zip'
ARC_ROOT = '视频下载不求人'

INCLUDE_FILES = (
    '启动下载器.bat',
    'app.py',
    'sources.py',
    'credentials.py',
    'engines.py',
    'downloader.py',
    'transcriber.py',
    'index.html',
    'requirements.txt',
    '使用说明.txt',
)

INCLUDE_DIRS = (
    'runtime/python',
    '.tools',
)

FORBIDDEN_PARTS = ('.local/', 'credentials/', '__pycache__/')


def build_zip(dest_zip: Path = OUT_ZIP) -> Path:
    missing = [name for name in INCLUDE_FILES if not (ROOT / name).is_file()]
    if not (ROOT / 'runtime/python/python.exe').is_file():
        missing.append('runtime/python/python.exe')
    if not (ROOT / '.tools/yt_dlp').is_dir():
        missing.append('.tools/yt_dlp')
    if missing:
        raise FileNotFoundError('缺少打包必需文件：' + ', '.join(missing))

    tmp_zip = dest_zip.with_suffix('.zip.part')
    if tmp_zip.exists():
        tmp_zip.unlink()

    count = 0
    with zipfile.ZipFile(tmp_zip, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for name in INCLUDE_FILES:
            zf.write(ROOT / name, f'{ARC_ROOT}/{name}')
            count += 1

        # Create empty output folder in the archive.
        zf.writestr(f'{ARC_ROOT}/下载视频/', b'')

        for rel_dir in INCLUDE_DIRS:
            base = ROOT / rel_dir
            for item in sorted(base.rglob('*')):
                if not item.is_file():
                    continue
                rel_posix = item.relative_to(ROOT).as_posix()
                if any(part in item.parts for part in ('__pycache__', '.local', 'credentials')):
                    continue
                if item.suffix.lower() in ('.pyc', '.pyo', '.mp4'):
                    continue
                zf.write(item, f'{ARC_ROOT}/{rel_posix}')
                count += 1

    # Privacy sanity check before replacing target.
    with zipfile.ZipFile(tmp_zip, 'r') as zf:
        for arcname in zf.namelist():
            lower = arcname.lower()
            if any(bad in lower for bad in FORBIDDEN_PARTS) or lower.endswith('.mp4'):
                raise RuntimeError(f'打包安全校验失败，检测到敏感或残留文件：{arcname}')

    tmp_zip.replace(dest_zip)
    size_mb = dest_zip.stat().st_size / 1024 / 1024
    print(f'打包完成：{dest_zip}（共 {count} 个文件，{size_mb:.2f} MB）')
    return dest_zip


if __name__ == '__main__':
    try:
        build_zip()
    except Exception as exc:
        print(f'打包失败：{exc}', file=sys.stderr)
        raise SystemExit(1)
