"""Property-based tests for cross-platform command quoting and remote path validation."""
import base64
import json
import re
import shlex
import subprocess
import unittest
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

from agent_hub.models import HubError
from agent_hub.ssh_client import (
    SshClient,
    powershell_command,
    powershell_literal,
    powershell_process_script,
    validate_remote_path,
)

# Strings with spaces, quotes, $, %, newlines, backslashes, shell metacharacters, and non-ASCII (no NUL).
_SHELL_TEXT = st.text(
    alphabet=st.characters(blacklist_characters='\x00', blacklist_categories=('Cs',)),
    min_size=0,
    max_size=60,
)
_NONEMPTY_NO_CTRL = st.text(
    alphabet=st.characters(blacklist_categories=('Cc', 'Cs')),
    min_size=1,
    max_size=40,
)
_PS_QUOTES = frozenset("'\u2018\u2019\u201a\u201b")


def _unescape_ps_single_quoted(literal: str) -> str:
    if len(literal) < 2 or literal[0] != "'" or literal[-1] != "'":
        raise AssertionError(f'Not a single-quoted PowerShell literal: {literal!r}')
    body = literal[1:-1]
    out = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch in _PS_QUOTES:
            if i + 1 >= len(body) or body[i + 1] != ch:
                raise AssertionError(f'Unescaped PowerShell quote {ch!r} at index {i} in {literal!r}')
            out.append(ch)
            i += 2
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _parse_windows_cmdline(cmdline: str) -> list[str]:
    """Parse a Windows CommandLineToArgvW-formatted string (for argv[1:]-style arguments)."""
    args = []
    i = 0
    n = len(cmdline)
    while i < n:
        while i < n and cmdline[i] in ' \t':
            i += 1
        if i >= n:
            break
        buf = []
        in_quotes = False
        while i < n:
            ch = cmdline[i]
            if not in_quotes and ch in ' \t':
                break
            if ch == '\\':
                bs_count = 0
                while i < n and cmdline[i] == '\\':
                    bs_count += 1
                    i += 1
                if i < n and cmdline[i] == '"':
                    buf.append('\\' * (bs_count // 2))
                    if bs_count % 2 == 1:
                        buf.append('"')
                        i += 1
                    else:
                        in_quotes = not in_quotes
                        i += 1
                else:
                    buf.append('\\' * bs_count)
            elif ch == '"':
                if in_quotes and i + 1 < n and cmdline[i + 1] == '"':
                    buf.append('"')
                    i += 2
                else:
                    in_quotes = not in_quotes
                    i += 1
            else:
                buf.append(ch)
                i += 1
        args.append(''.join(buf))
    return args


def _extract_ps_process_fields(script: str) -> tuple[str, str]:
    m = re.search(
        r"\$s\.FileName = ('(?:[^'\u2018\u2019\u201a\u201b]|''|\u2018\u2018|\u2019\u2019|\u201a\u201a|\u201b\u201b)*'); "
        r"\$s\.Arguments = ('(?:[^'\u2018\u2019\u201a\u201b]|''|\u2018\u2018|\u2019\u2019|\u201a\u201a|\u201b\u201b)*');",
        script,
    )
    if not m:
        raise AssertionError(f'Could not extract FileName/Arguments from script: {script!r}')
    return _unescape_ps_single_quoted(m.group(1)), _unescape_ps_single_quoted(m.group(2))


class CommandQuotingPropertyTests(unittest.TestCase):
    @settings(max_examples=80, deadline=None, derandomize=True, database=None)
    @given(argv=st.lists(_SHELL_TEXT, min_size=1, max_size=8))
    def test_posix_shlex_join_round_trips(self, argv):
        joined = shlex.join(argv)
        self.assertEqual(shlex.split(joined), argv)

    @settings(max_examples=80, deadline=None, derandomize=True, database=None)
    @given(value=_SHELL_TEXT)
    def test_powershell_literal_round_trips_all_quotes_and_unicode(self, value):
        lit = powershell_literal(value)
        self.assertEqual(_unescape_ps_single_quoted(lit), value)

    @settings(max_examples=80, deadline=None, derandomize=True, database=None)
    @given(argv=st.lists(_SHELL_TEXT, min_size=1, max_size=8))
    def test_windows_list2cmdline_round_trips(self, argv):
        # Empty string in list2cmdline becomes '""' which parses back to ''.
        cmdline = subprocess.list2cmdline(argv)
        self.assertEqual(_parse_windows_cmdline(cmdline), argv)

    @settings(max_examples=50, deadline=None, derandomize=True, database=None)
    @given(
        exe=_NONEMPTY_NO_CTRL,
        args=st.lists(_SHELL_TEXT, min_size=0, max_size=6),
        shell=st.sampled_from(['cmd', 'powershell']),
    )
    def test_powershell_command_preserves_argv_without_unescaped_metachars(self, exe, args, shell):
        argv = [exe, *args]
        cmd = powershell_command(argv, shell)
        self.assertLessEqual(len(cmd), 8000)
        # Outer command must be pure ASCII so SSH / cmd.exe locale never corrupts it.
        self.assertTrue(cmd.isascii())

        if shell == 'cmd':
            # No cmd.exe metacharacters in the outer launcher.
            for ch in '&|<>^%"\'\r\n$':
                self.assertNotIn(ch, cmd)
            parts = cmd.split(' ')
            self.assertEqual(parts[:4], ['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand'])
            encoded = parts[4]
        else:
            outer_exe, outer_args = _extract_ps_process_fields(cmd)
            self.assertEqual(outer_exe, 'powershell.exe')
            parsed_outer = _parse_windows_cmdline(outer_args)
            self.assertEqual(parsed_outer[:3], ['-NoProfile', '-NonInteractive', '-EncodedCommand'])
            encoded = parsed_outer[3]

        decoded_script = base64.b64decode(encoded).decode('utf-16le')
        self.assertEqual(decoded_script, powershell_process_script(argv))
        inner_exe, inner_args = _extract_ps_process_fields(decoded_script)
        self.assertEqual(inner_exe, exe)
        self.assertEqual(_parse_windows_cmdline(inner_args), args)

    @settings(max_examples=30, deadline=None, derandomize=True, database=None)
    @given(
        seg1=_NONEMPTY_NO_CTRL.filter(lambda s: '/' not in s),
        seg2=_NONEMPTY_NO_CTRL.filter(lambda s: '/' not in s),
    )
    def test_ssh_client_posix_command_round_trips_special_paths(self, seg1, seg2):
        py_path = f'/{seg1}/python3'
        data_dir = f'/{seg2}/hub data'
        client = SshClient('example-host', py_path, data_dir, platform='posix')
        captured = {}

        def fake_run(argv, **kwargs):
            captured['argv'] = argv
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'ok': True}).encode('utf-8'), stderr=b'')

        with patch('agent_hub.ssh_client.subprocess.run', side_effect=fake_run):
            res = client.call('list_agents', {'filter': 'all'})
        self.assertEqual(res, {'ok': True})
        remote_cmd = captured['argv'][-1]
        self.assertEqual(
            shlex.split(remote_cmd),
            [py_path, '-X', 'utf8', '-m', 'agent_hub', 'rpc', 'list_agents', '--arguments', '-', '--data-dir', data_dir],
        )

    @settings(max_examples=40, deadline=None, derandomize=True, database=None)
    @given(
        tail=st.text(
            alphabet=st.characters(blacklist_characters='<>"|?*:', blacklist_categories=('Cc', 'Cs')),
            min_size=1,
            max_size=25,
        )
    )
    def test_validate_remote_path_accepts_metacharacters_and_rejects_control_chars(self, tail):
        win_path = 'C:\\' + tail.replace('/', '\\')
        self.assertEqual(validate_remote_path(win_path, 'windows'), win_path)
        posix_path = '/' + tail
        self.assertEqual(validate_remote_path(posix_path, 'posix'), posix_path)
        with self.assertRaises(HubError):
            validate_remote_path(posix_path + '\n', 'posix')
        with self.assertRaises(HubError):
            validate_remote_path(win_path + '\x00', 'windows')


if __name__ == '__main__':
    unittest.main()
