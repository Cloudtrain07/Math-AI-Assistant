"""MySQL history, previews and the active image through a real app restart."""

import multiprocessing
import threading
import time
from contextlib import contextmanager

import httpx
from db_support import ConversationClient
import uvicorn

from api import create_api_app
from core.db.connection import Database
from core.runtime import build_runtime
from db_support import SEED_ACCOUNTS, db_database, free_port, mysql_params, seed_accounts
from test_api_chat import parse_sse
from test_api_images import VisionFakeClient, decode_data_url, last_image_part, make_png


def _serve(config, data_dir, port, stop, calls):
    class RecordingVision(VisionFakeClient):
        def chat_stream_with_usage(self, messages, **kwargs):
            calls.put(messages)
            yield from super().chat_stream_with_usage(messages, **kwargs)

    async def translate(parts):
        return ['译文：' + part for part in parts]

    db = Database(config)
    runtime = build_runtime(
        database=db, data_dir=data_dir, settings=None,
        env_file=data_dir / 'no-env', providers_file=data_dir / 'no-providers',
    )
    runtime.ui_providers = []
    runtime.client = RecordingVision()
    server = uvicorn.Server(uvicorn.Config(
        create_api_app(runtime, reasoning_translator=translate),
        host='127.0.0.1', port=port, log_level='warning',
    ))

    def request_stop():
        stop.wait()
        server.should_exit = True

    threading.Thread(target=request_stop, daemon=True).start()
    try:
        server.run()
    finally:
        db.close_all()


@contextmanager
def _app_process(db, data_dir):
    context = multiprocessing.get_context('spawn')
    port = free_port()
    stop = context.Event()
    calls = context.Queue()
    process = context.Process(target=_serve, args=(db._config, data_dir, port, stop, calls))
    process.start()
    try:
        with ConversationClient(base_url=f'http://127.0.0.1:{port}', timeout=10) as client:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and process.is_alive():
                try:
                    if client.get('/api/me').status_code == 401:
                        break
                except httpx.ConnectError:
                    pass
                time.sleep(0.05)
            else:
                raise AssertionError('Isolated application did not start')
            yield client, calls
    finally:
        stop.set()
        process.join(timeout=10)
        if process.is_alive():
            process.terminate()
            process.join(timeout=10)
        calls.close()
        calls.join_thread()
    assert process.exitcode == 0


def _sign_in(client, index=0):
    client.cookies.clear()
    account = SEED_ACCOUNTS[index]
    response = client.post('/api/login', json={
        'username': account['username'], 'password': account['password'],
    })
    assert response.status_code == 200


def _upload(client, image):
    response = client.post('/api/images', files={'file': ('edited.png', image, 'image/png')})
    assert response.status_code == 200, response.text
    return response.json()['image_id']


def _send(client, message, **fields):
    response = client.post('/api/chat', json={'message': message, **fields})
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    assert events[-1][0] == 'done', events
    assert events[-1][1]['save_status'] == 'saved', events[-1][1]
    return events


def _assert_model_color(calls, channel):
    image = last_image_part(calls.get(timeout=5))
    assert image is not None
    with decode_data_url(image['image_url']['url']) as sent:
        rgb = sent.convert('RGB').getpixel((1, 1))
    assert rgb[channel] > 245
    assert all(value < 10 for i, value in enumerate(rgb) if i != channel)


def _assert_previews(client, expected):
    response = client.get('/api/history')
    assert response.status_code == 200
    history = response.json()
    previews = history['image_previews']
    assert len(previews) == len(expected)
    for preview, image in zip(previews, expected):
        assert history['history'][preview['index']]['role'] == 'user'
        read = client.get('/api/history', params={'preview_id': preview['id']})
        assert read.status_code == 200
        assert read.headers['content-type'] == 'image/png'
        assert read.headers['cache-control'] == 'no-store'
        assert read.content == image
    return history


def test_old_previews_and_actual_followup_image_survive_process_restart(db_database, tmp_path):
    seed_accounts(db_database)
    data_dir = tmp_path / 'data'
    red = make_png(color=(255, 0, 0))
    blue = make_png(color=(0, 0, 255))
    with _app_process(db_database, data_dir) as (client, calls):
        _sign_in(client)
        cookies = dict(client.cookies)
        _send(client, '直接给我第一题的答案', image_id=_upload(client, red),
              level='初中', background=True, generation_id='restart-A')
        _assert_model_color(calls, 0)
        _send(client, '下一题，直接给我答案', image_id=_upload(client, blue))
        _assert_model_color(calls, 2)

    (data_dir / 'temp_images').rename(tmp_path / 'moved-temp-images')
    with _app_process(db_database, data_dir) as (client, calls):
        client.cookies.update(cookies)
        assert client.get('/api/me').json()['username'] == 'user1'
        history = _assert_previews(client, [red, blue])
        assert history['active_preview_id'] == history['image_previews'][-1]['id']
        assert history['preset'] == {'level': '初中', 'mode': '互动模式'}
        replay = client.post('/api/chat', json={'action': 'attach', 'generation_id': 'restart-A'})
        assert replay.status_code == 200
        restored_events = dict(parse_sse(replay.text))
        assert restored_events['start']['preview_id'] == history['image_previews'][0]['id']
        assert restored_events['done']['image_kept']
        assert client.get('/api/history').json()['active_preview_id'] == history['image_previews'][-1]['id']
        answers = [message for message in history['history'] if message['role'] == 'assistant']
        assert [answer['reasoning_text'] for answer in answers] == ['思考A', '思考B']
        translated = client.post('/api/reasoning/translate', json={'texts': [answers[-1]['reasoning_text']]})
        assert translated.json() == {'translations': ['译文：思考B']}

        _send(client, '刚才那张图里为什么角 A 等于角 B')
        _assert_model_color(calls, 2)
        with ConversationClient(base_url=client.base_url) as other:
            _sign_in(other, 1)
            assert other.get('/api/history').json()['history'] == []
            assert other.get('/api/history', params={'preview_id': history['active_preview_id']}).status_code == 404
            other_upload = _upload(other, red)
            assert client.post('/api/chat', json={'message': '其他账号的图', 'image_id': other_upload}).status_code == 400

        _send(client, '下一题，求方程 2x+3=11 的解')
        assert last_image_part(calls.get(timeout=5)) is None
        assert not _assert_previews(client, [red, blue]).get('active_preview_id')
        _send(client, '请看这道新题', image_id=_upload(client, blue))
        _assert_model_color(calls, 2)
        assert client.delete('/api/images').json()['ok']
        assert not _assert_previews(client, [red, blue, blue]).get('active_preview_id')

    with _app_process(db_database, data_dir) as (client, calls):
        client.cookies.update(cookies)
        assert not _assert_previews(client, [red, blue, blue]).get('active_preview_id')
        _send(client, '刚才那张图里为什么角 A 等于角 B')
        assert last_image_part(calls.get(timeout=5)) is None
