"""Spool 1.6: engine overlay, compact agent endpoints, parallel queue, typed MCP and audio tags."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import zipfile

import pytest

import app as module
import engine_update
from downloader import engine_options, validate_options

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(tmp_path):
    application = module.create_app(tmp_path, start_worker=False)
    application.config['TESTING'] = True
    client = application.test_client()
    client.token = re.search(r'name="local-token" content="([^"]+)"', client.get('/').text)[1]
    client.local_headers = {'X-Local-Token': client.token}
    client.agent_headers = {'Authorization': 'Bearer ' + application.extensions['agent_token']}
    client.store = application.extensions['store']
    client.downloads = application.extensions['downloads']
    client.store.set_folder(str(tmp_path / 'downloads'))
    return client


def add(client, count, status='completed', title='Video'):
    jobs = client.downloads.enqueue([f'https://example.com/{title}/{index}' for index in range(count)], validate_options({}))
    for job in jobs:
        client.downloads.update(job['id'], status=status, title=f'{title} {job["id"]}', files=['a.mp4'] if status == 'completed' else [])
    return jobs


# Validation messages

@pytest.mark.parametrize('field,label', [('mode', 'Format'), ('quality', 'Quality'), ('browser', 'Sign-in browser')])
def test_invalid_option_names_field_and_choices_without_echoing_value(field, label):
    with pytest.raises(ValueError) as error:
        validate_options({field: 'private-1080p-value'})
    message = str(error.value)
    assert message.startswith(f'{label} ({field}) must be one of:')
    assert 'private-1080p-value' not in message
    if field == 'quality':
        assert message.endswith('2160, 1440, 1080, 720, 480, best.')


# Compact agent endpoints

def test_summary_is_compact_and_bounded(client):
    add(client, 40)
    active = add(client, 2, status='downloading', title='Running')
    summary = client.get('/api/summary', headers=client.agent_headers).json
    assert 'jobs' not in summary
    assert {job['id'] for job in summary['active']} == {job['id'] for job in active}
    assert len(summary['recent']) == 5 and all(job['status'] == 'completed' for job in summary['recent'])
    assert summary['counts']['completed'] == 40 and summary['parallel'] == module.DEFAULT_PARALLEL
    assert summary['engine_status']['version'] and 'age_days' in summary['engine_status']
    assert len(json.dumps(summary)) < 12000
    assert client.get('/api/summary?recent=0').json['recent'] == []


def test_list_filters_searches_pages_and_fetches_ids(client):
    done = add(client, 3, title='Alpha')
    failed = add(client, 2, status='failed', title='Beta_%')
    listing = client.get('/api/jobs?status=failed').json
    assert {job['id'] for job in listing['jobs']} == {job['id'] for job in failed}
    assert all('file_paths' not in job for job in listing['jobs'])
    # LIKE wildcards in the search are literal.
    assert {job['id'] for job in client.get('/api/jobs?q=beta_%25').json['jobs']} == {job['id'] for job in failed}
    assert client.get('/api/jobs?q=zzz').json['jobs'] == []
    page = client.get('/api/jobs?limit=2').json
    assert page['count'] == 2 and page['has_more'] is True
    assert client.get('/api/jobs?limit=2&offset=4').json['count'] == 1
    picked = client.get('/api/jobs?ids=' + ','.join([done[0]['id'], failed[0]['id']])).json['jobs']
    assert {job['id'] for job in picked} == {done[0]['id'], failed[0]['id']}
    completed = next(job for job in picked if job['id'] == done[0]['id'])
    assert completed['file_paths'] == [str(Path(done[0]['folder']) / 'a.mp4')] and completed['format'] == 'original'
    assert client.get('/api/jobs?status=bogus').status_code == 400


def test_agent_wait_uses_one_batched_request_and_reports_unknown_ids(client, monkeypatch):
    import agent_client
    jobs = add(client, 2)
    calls = []
    class Client(agent_client.AgentClient):
        def __init__(self): pass
        def request(self, path, body=None, timeout=120):
            calls.append(path)
            return client.get(path, headers=client.agent_headers).json
    result = Client().wait([job['id'] for job in jobs], timeout=5)
    assert result['timed_out'] is False and len(calls) == 1 and calls[0].startswith('/api/jobs?ids=')
    with pytest.raises(ValueError, match='Unknown download ID'):
        Client().wait(['0' * 12], timeout=1)


def test_stale_agent_credential_is_explained_and_retried_once(client, tmp_path, monkeypatch):
    response = client.post('/api/jobs', json={}, headers={'Authorization': 'Bearer ' + 'x' * 43})
    assert response.status_code == 403 and response.json['stale_credential'] is True
    assert 'restarted' in response.json['error']
    assert client.post('/api/jobs', json={}).json['error'].startswith('Refresh this page')
    import agent_client
    attempts = []
    class Client(agent_client.AgentClient):
        def _request(self, path, body=None, timeout=120):
            attempts.append(path)
            if len(attempts) == 1:
                error = agent_client.AgentRequestError('stale', 'r')
                error.stale_credential = True
                raise error
            return {'ok': True}
    monkeypatch.setattr(agent_client.time, 'sleep', lambda _: None)
    assert Client(tmp_path / 'c.json', autostart=False).request('/api/summary') == {'ok': True}
    assert len(attempts) == 2


# Parallel queue

def test_parallel_setting_is_validated_and_persisted(client):
    assert client.post('/api/settings', json={'parallel': 3}, headers=client.local_headers).json['parallel'] == 3
    assert client.store.parallel() == 3
    for bad in (0, 5, '2', 2.0, True):
        assert client.post('/api/settings', json={'parallel': bad}, headers=client.local_headers).status_code == 400
    assert client.post('/api/settings', json={}, headers=client.local_headers).status_code == 400


def test_workers_respect_limit_and_start_in_queue_order(tmp_path, monkeypatch):
    store = module.Store(tmp_path)
    store.set_folder(str(tmp_path / 'downloads'))
    store.set_parallel(2)
    manager = module.Downloads(store, start_worker=False)
    lock, running, peak, order = threading.Lock(), [0], [0], []
    release = threading.Event()
    def run(job_id, attempt=None):
        with lock:
            order.append(job_id)
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        release.wait(5)
        with lock:
            running[0] -= 1
    monkeypatch.setattr(manager, 'run', run)
    jobs = manager.enqueue([f'https://example.com/{index}' for index in range(6)], validate_options({}))
    manager.start()
    deadline = time.monotonic() + 5
    while len(order) < 2 and time.monotonic() < deadline:
        time.sleep(.02)
    time.sleep(.2)
    assert len(order) == 2 and peak[0] == 2
    release.set()
    manager.queue.join()
    assert peak[0] == 2
    assert order == [job['id'] for job in jobs]


# Audio tagging

@pytest.mark.parametrize('mode,thumbnail', [('mp3', True), ('m4a', True), ('flac', True), ('wav', False), ('audio', False)])
def test_audio_modes_embed_metadata_and_supported_cover_art(mode, thumbnail):
    params = engine_options(validate_options({'mode': mode}))
    keys = [item['key'] for item in params['postprocessors']]
    assert keys[0] == 'FFmpegExtractAudio' and 'FFmpegMetadata' in keys
    assert ('EmbedThumbnail' in keys) is thumbnail and bool(params.get('writethumbnail')) is thumbnail
    if thumbnail:
        # Covers become JPEG before embedding: the release FFmpeg has no PNG encoder.
        convert = next(item for item in params['postprocessors'] if item['key'] == 'FFmpegThumbnailsConvertor')
        assert convert['format'] == 'jpg' and keys.index('FFmpegThumbnailsConvertor') < keys.index('EmbedThumbnail')


def test_spotify_and_video_modes_are_not_retagged():
    assert [item['key'] for item in engine_options(validate_options({'mode': 'mp3'}), tag_audio=False)['postprocessors']] == ['FFmpegExtractAudio']
    for mode in ('original', 'mp4', 'mkv'):
        params = engine_options(validate_options({'mode': mode}))
        assert not params.get('writethumbnail')
        assert not {'FFmpegMetadata', 'EmbedThumbnail'} & {item['key'] for item in params['postprocessors']}


# Engine overlay

def wheel(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def fake_pypi(monkeypatch, version='2099.1.2', corrupt=False, extra=None):
    yt = wheel({'yt_dlp/__init__.py': '', 'yt_dlp/version.py': f"__version__ = '{version}'\n",
                'yt_dlp-x.dist-info/METADATA': '', 'other/evil.py': 'ignored', **(extra or {})})
    ejs = wheel({'yt_dlp_ejs/__init__.py': ''})
    def release(name, pin=None):
        data = yt if name == 'yt-dlp' else ejs
        info = {'version': version if name == 'yt-dlp' else '0.8.0',
                'requires_dist': ['yt-dlp-ejs==0.8.0; extra == "default"']}
        digest = hashlib.sha256(data if not corrupt else b'other').hexdigest()
        return info, {'url': f'https://files.pythonhosted.org/{name}.whl', 'digests': {'sha256': digest}, 'data': data}
    monkeypatch.setattr(engine_update, '_release', release)
    # Exercise the real checksum check with the "downloaded" bytes.
    monkeypatch.setattr(engine_update, '_get', lambda url, limit, timeout=30: next(
        meta['data'] for name in ('yt-dlp', 'yt-dlp-ejs') for meta in [release(name)[1]] if meta['url'] == url))


@pytest.fixture
def engine_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_update, 'ENGINE_DIR', tmp_path / 'engine')
    monkeypatch.setattr(engine_update, 'POINTER', tmp_path / 'engine' / 'active.json')
    return tmp_path / 'engine'


def test_update_stages_only_engine_packages_and_records_pointer(engine_dir, monkeypatch):
    fake_pypi(monkeypatch)
    result = engine_update.update()
    assert result['updated'] is True and result['restart_needed'] is True and result['latest'] == '2099.1.2'
    pointer = json.loads((engine_dir / 'active.json').read_text())
    staged = engine_dir / pointer['directory']
    assert (staged / 'yt_dlp' / 'version.py').is_file() and (staged / 'yt_dlp_ejs' / '__init__.py').is_file()
    assert not (staged / 'other').exists() and pointer['ejs_version'] == '0.8.0'
    assert not [path for path in engine_dir.iterdir() if path.name.startswith('staging-')]
    assert engine_update.update()['message'].startswith('This engine is already staged')


def test_update_with_bad_checksum_or_unsafe_path_changes_nothing(engine_dir, monkeypatch):
    fake_pypi(monkeypatch, corrupt=True)
    with pytest.raises(ValueError):
        engine_update.update()
    assert not (engine_dir / 'active.json').exists()
    fake_pypi(monkeypatch, extra={'yt_dlp/../../escape.py': 'x'})
    with pytest.raises(ValueError, match='unsafe'):
        engine_update.update()
    assert not (engine_dir / 'active.json').exists()
    assert not [path for path in engine_dir.iterdir() if path.name.startswith('staging-')]
    assert not (engine_dir.parent / 'escape.py').exists()


def test_update_skips_when_current_is_newest(engine_dir, monkeypatch):
    import yt_dlp.version
    fake_pypi(monkeypatch, version=yt_dlp.version.__version__)
    assert engine_update.update()['updated'] is False


def overlay(data, version, init=''):
    folder = data / 'engine' / 'yt-dlp-test'
    (folder / 'yt_dlp').mkdir(parents=True)
    (folder / 'yt_dlp' / '__init__.py').write_text(init)
    (folder / 'yt_dlp' / 'version.py').write_text(f"__version__ = '{version}'\n")
    (data / 'engine' / 'active.json').write_text(json.dumps({'version': version, 'directory': 'yt-dlp-test'}))
    return folder


PROBE = ('import json, engine_update; state = engine_update.activate(); import yt_dlp, yt_dlp.version; '
         'print(json.dumps({"state": state, "version": yt_dlp.version.__version__, "file": yt_dlp.__file__}))')


def probe(data):
    output = subprocess.run([sys.executable, '-c', PROBE], cwd=ROOT, capture_output=True, text=True, timeout=60,
                            env={**os.environ, 'VIDEO_DOWNLOADER_DATA_DIR': str(data)})
    assert output.returncode == 0, output.stderr
    return json.loads(output.stdout.strip().splitlines()[-1])


def test_activate_loads_staged_engine_first(tmp_path):
    folder = overlay(tmp_path, '2099.1.2')
    result = probe(tmp_path)
    assert result['state']['source'] == 'updated' and result['version'] == '2099.1.2'
    assert Path(result['file']).resolve().is_relative_to(folder.resolve())


def test_broken_staged_engine_falls_back_to_bundled_and_is_marked(tmp_path):
    overlay(tmp_path, '2099.1.2', init='raise RuntimeError("broken engine")')
    result = probe(tmp_path)
    import engine_update
    # A fixed explanation reaches the API; exception text (paths, internals) stays in diagnostics.
    assert result['state'] == {'source': 'bundled', 'error': engine_update.OVERLAY_FAILED}
    assert result['version'] != '2099.1.2' and 'engine' not in Path(result['file']).parts[-3:-1]
    assert json.loads((tmp_path / 'engine' / 'active.json').read_text())['failed'] == engine_update.OVERLAY_FAILED
    # Later starts stay on the bundled engine instead of retrying a known-bad copy.
    assert probe(tmp_path)['state']['source'] == 'bundled'


def test_engine_restart_refuses_while_downloads_run(tmp_path):
    restarted = []
    application = module.create_app(tmp_path, start_worker=False, restart=lambda: restarted.append(True))
    client = application.test_client()
    headers = {'Authorization': 'Bearer ' + application.extensions['agent_token']}
    store = application.extensions['store']
    store.set_folder(str(tmp_path / 'downloads'))
    job = application.extensions['downloads'].enqueue(['https://example.com/a'], validate_options({}))[0]
    assert client.post('/api/engine/restart', json={}, headers=headers).status_code == 409 and not restarted
    application.extensions['downloads'].cancel(job['id'])
    assert client.post('/api/engine/restart', json={}, headers=headers).json['restarting'] is True and restarted


# MCP schema

def test_mcp_tools_publish_allowed_choices():
    import asyncio
    import mcp_server
    from mcp import Client
    async def run():
        async with Client(mcp_server.mcp) as client:
            return {tool.name: tool for tool in (await client.list_tools()).tools}
    tools = asyncio.run(run())
    assert {'list_downloads', 'wait_for_downloads', 'engine_status', 'update_engine', 'set_parallel_downloads'} <= set(tools)
    schema = json.dumps(tools['download_videos'].input_schema if hasattr(tools['download_videos'], 'input_schema') else tools['download_videos'].inputSchema)
    for value in ('mp4-best', 'flac', '1440', 'firefox'):
        assert f'"{value}"' in schema


def test_engine_routes_return_status_and_latest(client, monkeypatch, engine_dir):
    monkeypatch.setattr(engine_update, 'latest', lambda: '2099.1.2')
    checked = client.post('/api/engine/check', json={}, headers=client.agent_headers).json
    assert checked['latest'] == '2099.1.2' and checked['update_available'] is True and 'age_days' in checked
    monkeypatch.setattr(engine_update, 'update', lambda force=False: {'updated': True, 'restart_needed': True})
    assert client.post('/api/engine/update', json={}, headers=client.agent_headers).json['engine_status']['version']
    assert 'restart_needed' in client.post('/api/engine/reset', json={}, headers=client.agent_headers).json


def test_service_port_cannot_be_bound_twice():
    first = module.listen_socket(0)
    try:
        with pytest.raises(OSError):
            module.listen_socket(first.getsockname()[1])
    finally:
        first.close()


def test_losing_concurrent_service_leaves_running_jobs_alone(tmp_path):
    first = module.listen_socket(0)
    port = first.getsockname()[1]
    try:
        store = module.Store(tmp_path)
        store.set_folder(str(tmp_path / 'downloads'))
        job = module.Downloads(store, start_worker=False).enqueue(['https://example.com/a'], validate_options({}))[0]
        with pytest.raises(OSError):
            module.make_server(port=port, data_dir=tmp_path)
        assert store.get(job['id'])['status'] == 'queued'
    finally:
        first.close()
