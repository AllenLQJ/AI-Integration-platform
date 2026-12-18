"""Shared helpers for Hub tests."""

import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

# Never drive the developer's real Orca window from tests.
os.environ.pop('ORCA_CLI_COMMAND', None)

from agent_hub.service import Service


def ensure_work_item(service, request_id='wi-default', title='工作项', acceptance=None):
    args = dict(request_id=request_id, title=title)
    if acceptance is not None:
        args['acceptance'] = acceptance
    return service.call('create_work_item', args)['work_item_id']


def with_work_item(service, args, request_prefix='wi'):
    args = dict(args)
    if not args.get('work_item_id'):
        rid = args.get('request_id', 'task')
        args['work_item_id'] = ensure_work_item(service, request_id=f'{request_prefix}:{rid}')
    return args


class Fake:
    capabilities = ['read_only', 'edit_worktree', 'continue']
    remote_cancel = True
    def __init__(self):
        self.calls = 0
    def diagnose(self):
        return {'available': True, 'capabilities': self.capabilities}
    def run(self, task, cancel, event):
        self.calls += 1
        event('progress', {'message': 'started'})
        if task['prompt'] == 'wait':
            cancel.wait(30)
        return {'answer': task['prompt'], 'session_id': 'native-123'}


class PausedServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.service = Service(self.root / 'data', {'fake': Fake()}, per_agent_concurrency={'fake': 0})
        self.addCleanup(self.service.close)

    def task(self, request, **fields):
        task = self.service.submit(request, 'fake', request, str(self.root), 'read_only', **fields)
        return self.service.store.get(task['id'])


def git(cwd, *args):
    return subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, check=True).stdout


@contextmanager
def count_connections(store, counts):
    original = store.connection

    @contextmanager
    def counted(write=False):
        counts.append(1)
        with original(write=write) as db:
            yield db

    with patch.object(store, 'connection', counted):
        yield


@contextmanager
def trace_queries(store, queries, prefixes):
    original = store.connection

    def record(sql):
        if sql.lstrip().upper().startswith(prefixes):
            queries.append(sql)

    @contextmanager
    def traced():
        with original() as db:
            db.set_trace_callback(record)
            try:
                yield db
            finally:
                db.set_trace_callback(None)

    with patch.object(store, 'connection', traced):
        yield


@contextmanager
def count_queued_reads(store, calls):
    original = store.list

    def counted(states=None):
        if states == {'queued'}:
            calls.append(1)
        return original(states)

    with patch.object(store, 'list', counted):
        yield
