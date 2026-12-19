import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from agent_hub.processes import environment, run_process
from agent_hub.models import HubError


class ProcessTests(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'POSIX 独立 session')
    def test_detached_child_is_cleaned_on_cancel_and_timeout(self):
        import subprocess
        for cancelling in (True, False):
            with self.subTest(cancelling=cancelling), tempfile.TemporaryDirectory() as td:
                child_file = Path(td) / 'detached.pid'
                code = ('import subprocess,sys,time;from pathlib import Path;'
                        'p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],'
                        'start_new_session=True);Path(sys.argv[1]).write_text(str(p.pid));time.sleep(60)')
                cancel = threading.Event()
                timer = threading.Timer(.7, cancel.set)
                if cancelling: timer.start()
                try:
                    with self.assertRaises(HubError):
                        run_process([sys.executable, '-c', code, str(child_file)], td,
                                    environment(), cancel, time.time() + (5 if cancelling else .7),
                                    td, lambda *a: None)
                    pid = int(child_file.read_text())
                    for _ in range(50):
                        status = subprocess.run(['ps', '-p', str(pid), '-o', 'stat='],
                                                capture_output=True, text=True).stdout.strip()
                        if not status or status.startswith('Z'): break
                        time.sleep(.05)
                    self.assertTrue(not status or status.startswith('Z'), status)
                finally:
                    timer.cancel()

    @unittest.skipIf(os.name == 'nt', 'POSIX 进程扫描')
    def test_descendant_scan_runs_about_once_per_second(self):
        # Each scan forks `ps` over the whole host; scanning every 100 ms wait
        # tick kept ~20% of a core busy per running task.
        from agent_hub import processes
        calls = []
        real = processes.track_descendants
        with tempfile.TemporaryDirectory() as td, \
                patch.object(processes, 'track_descendants',
                             side_effect=lambda *a: calls.append(1) or real(*a)):
            rc, _, _, _ = run_process([sys.executable, '-c', 'import time;time.sleep(1.6)'], td,
                                      environment(), threading.Event(), time.time() + 30, td,
                                      lambda *a: None)
        self.assertEqual(rc, 0)
        self.assertLessEqual(len(calls), 3)

    def test_environment_isolation(self):
        old = os.environ.get('ANTHROPIC_API_KEY')
        os.environ['ANTHROPIC_API_KEY'] = 'not-a-real-key'
        try:
            self.assertNotIn('ANTHROPIC_API_KEY', environment())
            self.assertNotIn('CLAUDECODE', environment())
            if os.name == 'nt' and 'ProgramFiles' in os.environ:
                self.assertEqual(environment()['PROGRAMFILES'], os.environ['ProgramFiles'])
                self.assertEqual(environment()['SYSTEMDRIVE'], os.environ['SystemDrive'])
        finally:
            if old is None: os.environ.pop('ANTHROPIC_API_KEY', None)
            else: os.environ['ANTHROPIC_API_KEY'] = old

    def test_proxy_bypass_merges_user_entries_and_covers_lowercase(self):
        with patch.dict(os.environ, {'NO_PROXY': 'corp.example, localhost'}, clear=False):
            if os.name != 'nt':
                os.environ['no_proxy'] = 'internal.example'
            env = environment()
        entries = env['NO_PROXY'].split(',')
        for host in ('127.0.0.1', 'localhost', '::1', 'corp.example'):
            self.assertIn(host, entries)
        self.assertEqual(len(entries), len(set(entries)))
        if os.name != 'nt':
            self.assertIn('internal.example', entries)
            self.assertEqual(env['no_proxy'], env['NO_PROXY'])

    @unittest.skipIf(os.name == 'nt', 'POSIX 后代追踪')
    def test_missing_ps_degrades_to_process_group_cleanup(self):
        from agent_hub import processes
        real = processes.subprocess.check_output
        def no_ps(args, *rest, **kwargs):
            if args[0] == 'ps':
                raise PermissionError(1, 'Operation not permitted', 'ps')
            return real(args, *rest, **kwargs)
        with patch.object(processes.subprocess, 'check_output', no_ps), tempfile.TemporaryDirectory() as td:
            self.assertIsNone(processes.posix_processes())
            tracked = {}
            processes.track_descendants(os.getpid(), tracked)
            self.assertEqual(tracked, {})
            processes.stop_descendants({os.getpid(): 'unverifiable'})
            rc, out, _, _ = run_process([sys.executable, '-c', 'print("ok")'], td, environment(),
                                        threading.Event(), time.time() + 5, td, lambda *a: None)
            self.assertEqual((rc, out.strip()), (0, 'ok'))
            with self.assertRaises(HubError) as error:
                run_process([sys.executable, '-c', 'import time;time.sleep(30)'], td, environment(),
                            threading.Event(), time.time() + .3, td, lambda *a: None)
            self.assertEqual(error.exception.code, 'TIMED_OUT')

    def test_timeout_and_unicode_output(self):
        with tempfile.TemporaryDirectory(prefix='执行 中文 ') as td:
            rc, out, _, _ = run_process([sys.executable, '-c', 'print("中文")'], td,
                                        environment(), threading.Event(), time.time()+5, td, lambda *a: None)
            self.assertEqual(rc, 0)
            self.assertIn('中文', out)
            with self.assertRaises(HubError) as error:
                run_process([sys.executable, '-c', 'import time;time.sleep(30)'], td,
                            environment(), threading.Event(), time.time()+.2, td, lambda *a: None)
            self.assertEqual(error.exception.code, 'TIMED_OUT')
    def test_child_is_cleaned_when_parent_exits(self):
        with tempfile.TemporaryDirectory() as td:
            child_file = Path(td) / 'child.pid'
            code = ('import subprocess,sys,time;from pathlib import Path;'
                    'p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"]);'
                    'Path(sys.argv[1]).write_text(str(p.pid));time.sleep(.3)')
            rc, _, _, _ = run_process([sys.executable, '-c', code, str(child_file)], td,
                    environment(), threading.Event(), time.time()+10, td, lambda *a: None)
            pid = int(child_file.read_text())
            # The kill is asynchronous: Windows tears a job down after Close() returns, and
            # on Linux a killed orphan is a zombie until init reaps it. Wait, then judge.
            if os.name == 'nt':
                import ctypes
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED
                if handle:
                    try:
                        self.assertEqual(kernel32.WaitForSingleObject(handle, 10000), 0, 'child still running')
                    finally:
                        kernel32.CloseHandle(handle)
            else:
                deadline = time.monotonic() + 10
                while not _process_gone(pid) and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertTrue(_process_gone(pid), 'child still running')


def _process_gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:  # Linux: a killed child that init has not reaped yet is a zombie
        return Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()[0] == 'Z'
    except (OSError, IndexError):
        return False


class ProcessOutputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_child(self, source, event=lambda *_: None, **kwargs):
        return run_process([sys.executable, '-c', source], self.root, environment(),
            threading.Event(), time.time() + 4, self.root / 'logs', event, **kwargs)

    def test_reader_failure_stops_a_live_child_and_reaches_the_caller(self):
        payload = json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'answer'}})
        source = 'import time;print(' + repr(payload) + ',flush=True);time.sleep(30)'
        for error_type in (OSError, ValueError):
            with self.subTest(error_type=error_type):
                def broken_event(kind, data):
                    if kind == 'message':
                        raise error_type('synthetic persistence failure')
                start = time.monotonic()
                with patch.object(threading, 'excepthook'), self.assertRaises(HubError) as error:
                    self.run_child(source, broken_event)
                self.assertEqual(error.exception.code, 'PROCESS_STREAM_ERROR')
                self.assertEqual(error.exception.details['cause'], error_type.__name__)
                self.assertLess(time.monotonic() - start, 2.5)

    def test_explicit_cancellation_takes_priority_over_a_simultaneous_reader_error(self):
        cancel = threading.Event()
        payload = json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'answer'}})
        def callback(kind, data):
            if kind == 'message':
                cancel.set()
                raise OSError('callback failed while cancellation was requested')
        source = 'import time;print(' + repr(payload) + ',flush=True);time.sleep(10)'
        with self.assertRaises(HubError) as error:
            run_process([sys.executable, '-c', source], self.root, environment(), cancel,
                        time.time()+4, self.root / 'logs', callback)
        self.assertEqual(error.exception.code, 'CANCELLED')

    def test_cancellation_or_deadline_during_reader_cleanup_preserves_the_final_reason(self):
        for cancelling in (True, False):
            with self.subTest(cancelling=cancelling):
                cancel = threading.Event()
                deadline = [time.time()+4]
                payload = json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'answer'}})
                def callback(kind, data):
                    if kind == 'message':
                        raise OSError('stream failed before cleanup')
                original_join = threading.Thread.join
                def late_request(thread, timeout=None):
                    if timeout == 15:
                        if cancelling:
                            cancel.set()
                        else:
                            deadline[0] = time.time()-1
                    return original_join(thread, timeout)
                source = 'import time;print('+repr(payload)+',flush=True);time.sleep(10)'
                with patch.object(threading.Thread, 'join', late_request), self.assertRaises(HubError) as error:
                    run_process([sys.executable,'-c',source],self.root,environment(),cancel,
                        lambda:deadline[0],self.root/'logs',callback)
                self.assertEqual(error.exception.code, 'CANCELLED' if cancelling else 'TIMED_OUT')

    def test_process_wait_timeout_keeps_the_reason_and_reports_unconfirmed_stopping(self):
        class StuckProcess:
            pid = 2147483647
            def __init__(self):
                self.stdout, self.stderr = io.BytesIO(b'hello\n'), io.BytesIO()
            def poll(self): return None
            def wait(self, timeout=None): raise subprocess.TimeoutExpired('synthetic child', timeout)
            def stop_tree(self): self.wait(15)
            def close_tree(self): pass
            def close(self): self.stdout.close(); self.stderr.close()
        cancel = threading.Event(); cancel.set()
        with patch('agent_hub.processes.spawn_process', return_value=StuckProcess()):
            with self.assertRaises(HubError) as error:
                run_process(['synthetic'],self.root,environment(),cancel,time.time()+4,self.root/'logs',lambda *_:None)
        self.assertEqual(error.exception.code, 'CANCELLED')
        self.assertTrue(error.exception.details['wait_timeout'])
        self.assertFalse(error.exception.details['local_process_stopped'])

    def test_log_open_failure_is_reported_even_if_child_already_exited(self):
        original = Path.open
        def deny_log(path, *args, **kwargs):
            if path.name == 'stdout.log':
                raise OSError('synthetic disk failure')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'open', deny_log), patch.object(threading, 'excepthook'):
            with self.assertRaises(HubError) as error:
                self.run_child('print("hello")')
        self.assertEqual(error.exception.code, 'PROCESS_STREAM_ERROR')
        self.assertEqual(error.exception.details['stream'], 'stdout')

    def test_oversized_line_is_omitted_before_capture_and_fails_explicitly(self):
        captured = []
        with patch('agent_hub.processes.MAX_LINE_BYTES', 128, create=True):
            with self.assertRaises(HubError) as error:
                self.run_child('print("secret-body"*100)', stdout_line=captured.append)
        self.assertEqual(error.exception.code, 'OUTPUT_TOO_LARGE')
        self.assertEqual(captured, [])
        logged = (self.root / 'logs' / 'stdout.log').read_text(encoding='utf-8')
        self.assertIn('omitted', logged)
        self.assertNotIn('secret-body', logged)

    def test_stdout_budget_never_returns_a_partly_parsed_success(self):
        with patch('agent_hub.processes.MAX_STDOUT_BYTES', 256, create=True):
            with self.assertRaises(HubError) as error:
                self.run_child('for i in range(30):print("record-"+str(i))')
        self.assertEqual(error.exception.code, 'OUTPUT_TOO_LARGE')
        self.assertTrue(Path(error.exception.details['artifacts']['logs']['stdout']).is_file())

    def test_stderr_returns_a_bounded_tail_and_keeps_the_disk_log(self):
        with patch('agent_hub.processes.MAX_STDERR_BYTES', 64, create=True):
            code, _, stderr, logs = self.run_child('import sys;sys.stderr.write("prefix"*100+"TAIL_MARKER")')
        self.assertEqual(code, 0)
        self.assertLessEqual(len(stderr.encode()), 64)
        self.assertTrue(stderr.endswith('TAIL_MARKER'))
        self.assertTrue(logs['stderr_truncated'])
        self.assertGreater(Path(logs['stderr']).stat().st_size, 64)

    def test_protocol_callback_does_not_require_a_second_stdout_copy(self):
        captured = []
        with patch('agent_hub.processes.MAX_STDOUT_BYTES', 64, create=True):
            code, stdout, _, _ = self.run_child('for i in range(30):print("record-"+str(i))',
                parse_cli_events=False, stdout_line=captured.append, capture_stdout=False)
        self.assertEqual(code, 0)
        self.assertEqual(stdout, '')
        self.assertEqual(len(captured), 30)
