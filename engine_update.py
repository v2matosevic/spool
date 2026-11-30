"""Optional newer yt-dlp loaded from the user's data folder ahead of the bundled copy.

The packaged app freezes yt-dlp at build time, and platforms change faster than
installers ship. An update downloads the official PyPI wheels (SHA-256 checked),
stages them under DATA/engine and activates them on the next service start. If
the staged engine fails to import, startup falls back to the bundled engine and
records why. Extraction code itself stays upstream and unmodified.
"""
from __future__ import annotations

import compileall  # noqa: F401  (imported here so frozen builds include it)
from datetime import date, datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import uuid
import zipfile
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from runtime import DATA, private_json

ENGINE_DIR = DATA / 'engine'
POINTER = ENGINE_DIR / 'active.json'
PYPI = 'https://pypi.org/pypi/{name}/json'
PACKAGES = ('yt_dlp', 'yt_dlp_ejs')
MAX_WHEEL_BYTES = 40 * 1024 * 1024
MAX_EXTRACTED_BYTES = 150 * 1024 * 1024
OVERLAY_FAILED = ('The updated engine could not be loaded, so Spool is using the bundled engine. '
                  'Update again or reset; details are in Diagnostics.')
_state = None
_update_lock = threading.Lock()


def version_tuple(value):
    parts = re.findall(r'\d+', str(value or ''))
    return tuple(int(part) for part in parts[:4])


def version_date(value):
    parts = version_tuple(value)
    try:
        return date(*parts[:3]) if len(parts) >= 3 else None
    except ValueError:
        return None


def age_days(value, today=None):
    released = version_date(value)
    return ((today or date.today()) - released).days if released else None


def _read_pointer():
    try:
        info = json.loads(POINTER.read_text(encoding='utf-8'))
        return info if isinstance(info, dict) else {}
    except (OSError, ValueError):
        return {}


def _overlay_path(info):
    name = info.get('directory')
    if not isinstance(name, str) or not re.fullmatch(r'[0-9A-Za-z._-]{1,80}', name):
        return None
    path = ENGINE_DIR / name
    return path if (path / 'yt_dlp' / '__init__.py').is_file() else None


def _purge_modules():
    for name in list(sys.modules):
        if name.split('.')[0] in PACKAGES:
            del sys.modules[name]


def _record(event, level='info', **fields):
    try:
        import diagnostics as diag
        diag.record(event, level, **fields)
    except Exception:
        pass


def activate():
    """Put a staged engine first on sys.path. Call before anything imports yt_dlp."""
    global _state
    if _state is not None:
        return _state
    info = _read_pointer()
    path = _overlay_path(info) if not info.get('failed') else None
    if path is None or any(name.split('.')[0] in PACKAGES for name in sys.modules):
        _state = {'source': 'bundled', 'error': info.get('failed')}
        return _state
    sys.path.insert(0, str(path))
    try:
        import yt_dlp
        import yt_dlp.version
        loaded = Path(yt_dlp.__file__).resolve()
        if path.resolve() not in loaded.parents:
            raise ImportError('The staged engine did not take precedence over the bundled copy.')
        if version_tuple(yt_dlp.version.__version__) != version_tuple(info.get('version')):
            raise ImportError('The staged engine reports a different version than recorded.')
        _state = {'source': 'updated', 'version': yt_dlp.version.__version__, 'directory': path.name}
        _record('engine.overlay_active', version=yt_dlp.version.__version__)
    except Exception as error:
        try:
            sys.path.remove(str(path))
        except ValueError:
            pass
        _purge_modules()
        # Detail goes to local diagnostics only; the API shows a fixed explanation
        # so exception text (which can include paths) never reaches a response.
        message = OVERLAY_FAILED
        info['failed'] = message
        try:
            private_json(POINTER, info)
        except OSError:
            pass
        _record('engine.overlay_failed', 'error', version=info.get('version'),
                problem=f'{type(error).__name__}: {str(error)[:300]}')
        _state = {'source': 'bundled', 'error': message}
    return _state


def bundled_version():
    try:
        import importlib.metadata
        return importlib.metadata.version('yt-dlp')
    except Exception:
        return None


def status():
    state = activate()
    import yt_dlp.version
    current = yt_dlp.version.__version__
    info = _read_pointer()
    staged = info.get('version') if _overlay_path(info) and not info.get('failed') else None
    return {'version': current, 'released': str(version_date(current) or ''), 'age_days': age_days(current),
            'source': state.get('source', 'bundled'), 'bundled_version': bundled_version(),
            'staged_version': staged if staged and version_tuple(staged) != version_tuple(current) else None,
            'restart_needed': bool(staged and version_tuple(staged) != version_tuple(current))
                              or (state.get('source') == 'updated' and not POINTER.exists()),
            'last_error': state.get('error') or info.get('failed'),
            'checked_latest': info.get('checked_latest'), 'checked_at': info.get('checked_at')}


def _context():
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _get(url, limit, timeout=30):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in {'pypi.org', 'files.pythonhosted.org'}:
        raise ValueError('Engine updates download only from the official Python Package Index.')
    request = Request(url, headers={'User-Agent': 'Spool-engine-update'})
    with urlopen(request, timeout=timeout, context=_context()) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('The engine download is larger than expected.')
    return data


def _release(name, version=None):
    url = PYPI.format(name=name) if version is None else f'https://pypi.org/pypi/{name}/{version}/json'
    data = json.loads(_get(url, 8 * 1024 * 1024))
    wheels = [item for item in data.get('urls', []) if item.get('packagetype') == 'bdist_wheel'
              and str(item.get('filename', '')).endswith('-py3-none-any.whl') and not item.get('yanked')]
    if not wheels or not wheels[0].get('digests', {}).get('sha256'):
        raise ValueError(f'No verifiable {name} wheel was published for this version.')
    return data['info'], wheels[0]


def latest():
    info, _ = _release('yt-dlp')
    pointer = _read_pointer()
    pointer.update(checked_latest=info['version'], checked_at=datetime.now(timezone.utc).isoformat())
    try:
        private_json(POINTER, pointer)
    except OSError:
        pass
    return info['version']


def _wheel(meta):
    data = _get(meta['url'], MAX_WHEEL_BYTES, timeout=120)
    if hashlib.sha256(data).hexdigest() != meta['digests']['sha256']:
        raise ValueError('The downloaded engine failed its checksum. Nothing was changed.')
    return data


def _extract(data, target):
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for member in archive.infolist():
            name = member.filename
            top = name.split('/')[0]
            if top not in PACKAGES or member.is_dir():
                continue
            parts = name.split('/')
            if name.startswith('/') or '\\' in name or '..' in parts or ':' in name:
                raise ValueError('The engine package contains an unsafe path.')
            total += member.file_size
            if total > MAX_EXTRACTED_BYTES:
                raise ValueError('The engine package is larger than expected.')
            destination = target.joinpath(*parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, destination.open('xb') as handle:
                shutil.copyfileobj(source, handle)


def update(force=False):
    """Download and stage the newest yt-dlp. Takes effect after a service restart."""
    if not _update_lock.acquire(blocking=False):
        raise ValueError('An engine update is already running.')
    try:
        import yt_dlp.version
        current = yt_dlp.version.__version__
        info, wheel = _release('yt-dlp')
        newest = info['version']
        pointer = _read_pointer()
        staged = pointer.get('version') if _overlay_path(pointer) and not pointer.get('failed') else None
        if not force and version_tuple(newest) <= version_tuple(current):
            return {'updated': False, 'version': current, 'latest': newest, 'restart_needed': False,
                    'message': 'The engine is already up to date.'}
        if not force and staged and version_tuple(staged) == version_tuple(newest):
            return {'updated': True, 'version': current, 'latest': newest, 'restart_needed': True,
                    'message': 'This engine is already staged. Restart the Spool service to use it.'}
        pin = next((re.search(r'==\s*([0-9][^;\s,]*)', item).group(1) for item in info.get('requires_dist') or []
                    if item.replace('_', '-').startswith('yt-dlp-ejs') and '==' in item), None)
        _, ejs = _release('yt-dlp-ejs', pin)
        ENGINE_DIR.mkdir(parents=True, exist_ok=True)
        staging = ENGINE_DIR / ('staging-' + uuid.uuid4().hex)
        staging.mkdir()
        try:
            _extract(_wheel(wheel), staging)
            _extract(_wheel(ejs), staging)
            init = staging / 'yt_dlp' / '__init__.py'
            version_file = (staging / 'yt_dlp' / 'version.py').read_text(encoding='utf-8')
            if not init.is_file() or not (staging / 'yt_dlp_ejs' / '__init__.py').is_file():
                raise ValueError('The engine package is incomplete.')
            if version_tuple(re.search(r"__version__\s*=\s*'([^']+)'", version_file).group(1)) != version_tuple(newest):
                raise ValueError('The engine package does not match its published version.')
            # Compile once now so the next start does not pay for ~2,000 modules.
            compileall.compile_dir(str(staging), quiet=1, workers=1)
            final = ENGINE_DIR / ('yt-dlp-' + '.'.join(str(part) for part in version_tuple(newest)))
            if final.exists():
                shutil.rmtree(final)
            staging.rename(final)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        previous = _overlay_path(pointer)
        private_json(POINTER, {'version': newest, 'ejs_version': pin, 'directory': final.name,
                               'installed_at': datetime.now(timezone.utc).isoformat(),
                               'checked_latest': newest, 'checked_at': datetime.now(timezone.utc).isoformat()})
        # Keep the engine in use now (for rollback) and the new one; drop older staged copies.
        keep = {final.name, (_state or {}).get('directory'), previous.name if previous else None}
        for child in ENGINE_DIR.iterdir():
            if child.is_dir() and child.name not in keep and (child.name.startswith('yt-dlp-') or child.name.startswith('staging-')):
                shutil.rmtree(child, ignore_errors=True)
        _record('engine.update_staged', previous=current, version=newest)
        return {'updated': True, 'version': current, 'latest': newest, 'restart_needed': True,
                'message': f'yt-dlp {newest} is ready. Restart the Spool service to use it.'}
    finally:
        _update_lock.release()


def reset():
    """Return to the bundled engine on the next start."""
    try:
        POINTER.unlink()
    except FileNotFoundError:
        pass
    _record('engine.overlay_reset')
    return {'restart_needed': (_state or {}).get('source') == 'updated'}
