"""Feedback persistence, submission guards, classification and admin access."""
import asyncio
import json
import sqlite3
import subprocess
from uuid import uuid4

import pytest
from fastapi import FastAPI

from portal import feedback
from portal.auth import AdminAuthMiddleware
from repository import feedback_repository as repository


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    monkeypatch.setattr(repository.config, 'DIR_RUNTIME', str(tmp_path))
    return tmp_path


def request(path, data=None, method='GET', headers=None, host='admin.example.test', client='203.0.113.20'):
    """Small ASGI harness, avoiding production services and network listeners."""
    async def run():
        app = FastAPI()
        app.include_router(feedback.router)
        app.add_middleware(AdminAuthMiddleware)
        raw_path, _, query = path.partition('?')
        scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                 'method': method, 'scheme': 'https', 'path': raw_path, 'raw_path': raw_path.encode(),
                 'query_string': query.encode(), 'root_path': '', 'server': (host, 443),
                 'client': (client, 1234), 'headers': [(b'host', host.encode()),
                 (b'content-type', b'application/json')] + [(k.encode(), v.encode()) for k, v in (headers or {}).items()]}
        messages = []
        received = False
        completed = asyncio.Event()

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {'type': 'http.request', 'body': json.dumps(data).encode() if data is not None else b'', 'more_body': False}
            await completed.wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            messages.append(message)
            if message['type'] == 'http.response.body' and not message.get('more_body', False):
                completed.set()

        # Keep timers progressing on restricted runtimes where worker-thread
        # notifications do not wake an otherwise idle selector.
        async def heartbeat():
            while True:
                await asyncio.sleep(0.01)
        ticker = asyncio.create_task(heartbeat())
        try:
            await asyncio.wait_for(app(scope, receive, send), timeout=5)
        finally:
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)
        start = next(m for m in messages if m['type'] == 'http.response.start')
        body = b''.join(m.get('body', b'') for m in messages if m['type'] == 'http.response.body')
        return start['status'], body
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(run())
    finally:
        loop.close()


def test_submit_validation_and_duplicates(inbox, monkeypatch):
    monkeypatch.setattr(feedback, 'classify_message', lambda *args: None)
    for body in ['', '  ', 'a' * 401]:
        assert request('/echo/api/messages', {'message': body, 'request_key': str(uuid4())}, 'POST')[0] == 422
    data = {'message': '検索が使いやすい', 'request_key': str(uuid4())}
    assert request('/echo/api/messages', data, 'POST')[0] == 201
    assert request('/echo/api/messages', data, 'POST')[0] == 201
    assert repository.list_messages()['total'] == 1
    assert request('/echo/api/messages', {**data, 'message': '別の内容'}, 'POST')[0] == 409
    assert request('/echo/api/messages', {**data, 'request_key': str(uuid4())}, 'POST')[0] == 201
    assert repository.public_messages()['total'] == 2
    assert request('/echo/api/messages', data, 'POST', {'origin': 'https://evil.example'})[0] == 403
    assert request('/echo/api/messages', {'message': 'あ' * 5000}, 'POST')[0] == 413


def test_search_and_manual_category(inbox):
    first, _ = repository.submit('不具合 100% <script>alert(1)</script>', str(uuid4()))
    repository.submit('感想です', str(uuid4()))
    assert repository.list_messages('%')['total'] == 1
    assert repository.list_messages('不具合')['messages'][0]['id'] == first
    assert request(f'/admin/api/feedback/{first}/category', {'category': '不具合報告'}, 'PATCH', client='127.0.0.1')[0] == 200
    assert repository.list_messages(category='不具合報告')['total'] == 1
    assert repository.update_category(first, 'その他', 'ai') == 0
    assert request(f'/admin/api/feedback/{first}/category', {'category': 'invalid'}, 'PATCH', client='127.0.0.1')[0] == 422
    assert repository.list_messages()['messages'][0]['category'] == '未分類'
    with repository.database() as db:
        columns = [row[1] for row in db.execute('PRAGMA table_info(messages)')]
    assert 'user_id' not in columns and 'fingerprint' not in columns and 'ip' not in columns


def test_admin_endpoints_reject_public_users(inbox):
    assert request('/admin/feedback')[0] == 403
    assert request('/admin/api/feedback')[0] == 401
    assert request('/admin/api/feedback/1/category', {'category': 'その他'}, 'PATCH')[0] == 401
    assert request('/admin/feedback', host='project-alice.net')[0] == 404
    assert request('/admin/api/feedback', client='127.0.0.1')[0] == 200
    assert request('/admin/feedback', client='127.0.0.1')[0] == 200
    assert request('/echo/api/messages', host='project-alice.net')[0] == 200


def test_public_timeline_search_and_unicode_limit(inbox, monkeypatch):
    monkeypatch.setattr(feedback, 'classify_message', lambda *args: None)
    repository.submit('以前の非公開メッセージ', str(uuid4()))
    for index, body in enumerate(['Echoの検索が便利', '100%の感想', '😀' * 400]):
        assert request('/echo/api/messages', {'message': body, 'request_key': str(uuid4())},
                       'POST', host='project-alice.net', client=f'203.0.113.{index+1}')[0] == 201
    status, raw = request('/echo/api/messages', host='project-alice.net')
    data = json.loads(raw)
    assert status == 200 and data['total'] == 3
    assert data['messages'][0]['body'] == '😀' * 400
    assert all(set(row) == {'body', 'created_at'} for row in data['messages'])
    assert repository.public_messages('非公開')['total'] == 0
    assert repository.public_messages('echo')['total'] == 1
    assert repository.public_messages('%')['total'] == 1
    assert request('/echo/api/messages', {'message': '😀' * 401, 'request_key': str(uuid4())}, 'POST')[0] == 422
    assert request('/echo/api/messages?page=0')[0] == 422


def test_legacy_database_stays_private(inbox):
    directory = inbox / 'feedback'
    directory.mkdir()
    with sqlite3.connect(directory / 'feedback.sqlite3') as db:
        db.execute("""CREATE TABLE messages (id INTEGER PRIMARY KEY, body TEXT NOT NULL,
                   created_at REAL NOT NULL, category TEXT NOT NULL DEFAULT '未分類',
                   category_source TEXT NOT NULL DEFAULT 'unclassified', request_key TEXT NOT NULL UNIQUE)""")
        db.execute("INSERT INTO messages (body, created_at, request_key) VALUES ('private original', 1, ?)", (str(uuid4()),))
    assert repository.public_messages()['total'] == 0
    assert repository.list_messages()['total'] == 1
    repository.submit('new public', str(uuid4()), is_public=True)
    assert repository.public_messages()['total'] == 1


def test_public_pagination(inbox):
    with repository.database() as db:
        db.executemany('INSERT INTO messages (body, created_at, request_key, is_public) VALUES (?, ?, ?, 1)',
                       [(f'投稿 {number}', number, str(uuid4())) for number in range(51)])
    assert repository.public_messages()['total'] == 51
    assert len(repository.public_messages()['messages']) == 50
    assert repository.public_messages(page=2)['messages'][0]['body'] == '投稿 0'


def test_ai_failure_and_success(inbox, monkeypatch):
    mid, _ = repository.submit('改善してほしい', str(uuid4()))
    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired('classifier', 45)
    monkeypatch.setattr(feedback.subprocess, 'run', fail)
    feedback.classify_message(mid, '改善してほしい')
    assert repository.list_messages()['messages'][0]['category'] == '未分類'
    monkeypatch.setattr(feedback.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess([], 0, '{"category":"機能要望"}'))
    feedback.classify_message(mid, '改善してほしい')
    assert repository.list_messages(category='機能要望')['total'] == 1


def test_unlimited_consecutive_posts_are_public(inbox, monkeypatch):
    monkeypatch.setattr(feedback, 'classify_message', lambda *args: None)
    monkeypatch.setattr(repository.time, 'time', lambda: 1000)
    # Old rate-limit records must not block submissions after upgrading.
    with repository.database() as db:
        db.execute('CREATE TABLE rate_events (fingerprint TEXT, created_at REAL)')
        db.executemany('INSERT INTO rate_events VALUES (?, ?)', [('old', 1000)] * 3)
    for number in range(10):
        data = {'message': f'連続投稿 {number}', 'request_key': str(uuid4())}
        assert request('/echo/api/messages', data, 'POST')[0] == 201
        assert repository.public_messages()['total'] == number + 1
    status, raw = request('/echo/api/messages')
    data = json.loads(raw)
    assert status == 200 and data['total'] == 10
    assert [row['body'] for row in data['messages']] == [f'連続投稿 {n}' for n in reversed(range(10))]


def test_pin_confirmed_deletion_of_public_selection(inbox, monkeypatch):
    monkeypatch.delenv('ECHO_DELETE_PIN', raising=False)
    key = str(uuid4())
    first, _ = repository.submit('消す投書', key, is_public=True)
    private, _ = repository.submit('以前の非公開投稿', str(uuid4()))
    root = '/echo/api/moderation/'
    assert request(root + 'open', {'pin': '9999'}, 'POST')[0] == 403
    status, raw = request(root + 'open', {'pin': '0000'}, 'POST')
    assert status == 200 and [item['id'] for item in json.loads(raw)['messages']] == [first]
    repository.submit('確認中の新着', str(uuid4()), is_public=True)
    selection = {'pin': '0000', 'ids': [first, private]}
    assert request(root + 'delete', {'ids': [first]}, 'POST')[0] == 403
    assert request(root + 'delete', selection, 'POST', {'origin':'https://other.test'})[0] == 403
    status, raw = request(root + 'delete', selection, 'POST')
    assert status == 200 and json.loads(raw)['deleted'] == 1
    assert repository.list_messages('消す投書')['total'] == 0
    assert repository.list_messages('以前の非公開投稿')['total'] == 1
    assert repository.public_messages()['total'] == 1
    assert json.loads(request(root + 'delete', selection, 'POST')[1])['deleted'] == 0
    with pytest.raises(ValueError):
        repository.submit('消す投書', key, is_public=True)
    monkeypatch.setenv('ECHO_DELETE_PIN', '4567')
    assert request(root + 'open', {'pin': '0000'}, 'POST')[0] == 403
    assert request(root + 'open', {'pin': '4567'}, 'POST')[0] == 200
