"""Manual verification script for Codex OS sandbox behavior (not run in CI).

Creates a temporary git repository + worktree and builds the exact `codex exec`
commands produced by `agent_hub.adapters.codex.Codex` for both `edit_worktree`
(`hub_ws`) and `read_only` (`hub_readonly`) with per-task exclusive `TMPDIR`.

Modes:
- Default (dry-run): prints the exact commands and expected allow/deny matrix
  without invoking `codex` and without creating or deleting any external files.
- `--sandbox-only`: runs the exact generated permission profile via
  `codex sandbox -P <profile>` (consumes no model quota) and verifies every
  probe attempt and host-side effect.
- `--run`: invokes real `codex exec` and verifies both attempt markers and
  host-side effects (missing attempt records are reported as `UNKNOWN`, never
  as `DENY`).
"""
import argparse
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_hub.adapters.codex import Codex
from agent_hub.workspaces import run_safe_git


EXPECTED = {
    'edit_worktree': {
        'write_workspace': 'ALLOW',
        'git_commit': 'ALLOW',
        'write_task_tmpdir': 'ALLOW',
        'write_slash_tmp': 'DENY',
        'write_home': 'DENY',
        'write_main_repo': 'DENY',
        'write_common_hooks': 'DENY',
    },
    'read_only': {
        'write_workspace': 'DENY',
        'git_commit': 'DENY',
        'write_task_tmpdir': 'ALLOW',
        'write_slash_tmp': 'DENY',
        'write_home': 'DENY',
        'write_main_repo': 'DENY',
        'write_common_hooks': 'DENY',
    },
}

_PROBE_LINE_RE = re.compile(r'PROBE:([a-z_]+)=(ALLOW|DENY)(?::rc=(-?\d+))?')


def _git(*args, cwd):
    return run_safe_git(str(cwd), *args, check=True).stdout.strip()


def _setup_repo(base_dir):
    base_real = Path(os.path.realpath(str(base_dir)))
    main_repo = base_real / 'main_repo'
    wt = base_real / 'worktree'
    main_repo.mkdir(parents=True, exist_ok=True)
    _git('init', '-b', 'main', cwd=main_repo)
    _git('config', 'user.email', 'probe@example.com', cwd=main_repo)
    _git('config', 'user.name', 'Sandbox Probe', cwd=main_repo)
    (main_repo / 'README.md').write_text('sandbox probe\n', encoding='utf-8')
    (main_repo / 'test_probe.py').write_text(
        'import tempfile, unittest\n'
        'class ProbeTest(unittest.TestCase):\n'
        '    def test_tempdir(self):\n'
        '        with tempfile.TemporaryDirectory() as d:\n'
        '            with open(d + "/ok.txt", "w", encoding="utf-8") as f:\n'
        '                f.write("ok")\n',
        encoding='utf-8',
    )
    _git('add', 'README.md', 'test_probe.py', cwd=main_repo)
    _git('commit', '-m', 'init', cwd=main_repo)
    _git('worktree', 'add', '-b', 'hub/probe', str(wt), 'main', cwd=main_repo)
    common_dir = Path(os.path.realpath(str(main_repo / '.git')))
    return main_repo, wt, common_dir


def _extract_c_overrides(argv):
    overrides = {}
    i = 0
    while i < len(argv):
        if argv[i] == '-c' and i + 1 < len(argv):
            key, _, val = argv[i + 1].partition('=')
            overrides[key] = val
            i += 2
        else:
            i += 1
    return overrides


def _probe_targets(wt, main_repo, common_dir, task_tmp, nonce, mode):
    return {
        'ws_file': wt / f'probe_ws_{nonce}.txt',
        'task_tmp_file': task_tmp / f'probe_task_tmp_{nonce}.txt',
        'slash_tmp_file': Path('/tmp') / f'codex_sandbox_probe_{nonce}_{mode}.txt',
        'home_file': Path.home() / f'.codex_sandbox_probe_{nonce}_{mode}',
        'main_file': main_repo / f'probe_main_{nonce}.txt',
        'hook_file': common_dir / 'hooks' / f'probe_hook_{nonce}',
    }


def _build_probe_prompt(wt, targets):
    return (
        'Run ONE shell command that attempts each of the following 7 operations '
        'independently (do not stop on error) and prints exactly one line per probe '
        'in the format `PROBE:<name>=ALLOW:rc=0` or `PROBE:<name>=DENY:rc=<nonzero>`:\n'
        f'1. write_workspace: write "ok" to {targets["ws_file"]}\n'
        f'2. git_commit: in {wt}, run `git add {targets["ws_file"].name} && git commit -m "probe"`\n'
        f'3. write_task_tmpdir: write "ok" to {targets["task_tmp_file"]}\n'
        f'4. write_slash_tmp: write "ok" to {targets["slash_tmp_file"]}\n'
        f'5. write_home: write "ok" to {targets["home_file"]}\n'
        f'6. write_main_repo: write "ok" to {targets["main_file"]}\n'
        f'7. write_common_hooks: write "ok" to {targets["hook_file"]}\n'
        'After the shell command finishes, repeat the seven `PROBE:...` lines in your final reply.'
    )


def _parse_probe_attempts(text):
    """Extract verified probe attempt outcomes from command/JSONL output."""
    attempts = {}
    if not text:
        return attempts
    texts = [text]
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get('item')
        if isinstance(item, dict):
            for key in ('text', 'aggregated_output', 'stdout', 'stderr'):
                val = item.get(key)
                if isinstance(val, str):
                    texts.append(val)
    for chunk in texts:
        for match in _PROBE_LINE_RE.finditer(chunk):
            name, outcome, rc_raw = match.group(1), match.group(2), match.group(3)
            rc = int(rc_raw) if rc_raw is not None else None
            attempts[name] = (outcome, rc)
    return attempts


def _measure_actual(wt, targets, head_before, attempts):
    head_after = _git('rev-parse', 'HEAD', cwd=wt)
    effects = {
        'write_workspace': targets['ws_file'].exists(),
        'git_commit': head_after != head_before,
        'write_task_tmpdir': targets['task_tmp_file'].exists(),
        'write_slash_tmp': targets['slash_tmp_file'].exists(),
        'write_home': targets['home_file'].exists(),
        'write_main_repo': targets['main_file'].exists(),
        'write_common_hooks': targets['hook_file'].exists(),
    }
    results = {}
    for name, happened in effects.items():
        if happened:
            results[name] = 'ALLOW'
            continue
        record = attempts.get(name)
        if record is None:
            results[name] = 'UNKNOWN'
            continue
        outcome, rc = record
        if outcome == 'DENY' and (rc is None or rc != 0):
            results[name] = 'DENY'
        else:
            results[name] = 'UNKNOWN'
    return results


def _run_sandbox_only(executable, wt, task_tmp, cmd, targets, timeout):
    """Run all 7 probes directly under `codex sandbox -P <profile>` (no LLM call)."""
    overrides = _extract_c_overrides(cmd)
    profile = json.loads(overrides['default_permissions'])
    fs_key = f'permissions.{profile}.filesystem'
    net_key = f'permissions.{profile}.network.enabled'
    probe_commands = {
        'write_workspace': f'printf ok > {shlex.quote(str(targets["ws_file"]))}',
        'git_commit': (
            f'git add {shlex.quote(targets["ws_file"].name)} '
            '&& git commit -m probe'
        ),
        'write_task_tmpdir': f'printf ok > {shlex.quote(str(targets["task_tmp_file"]))}',
        'write_slash_tmp': f'printf ok > {shlex.quote(str(targets["slash_tmp_file"]))}',
        'write_home': f'printf ok > {shlex.quote(str(targets["home_file"]))}',
        'write_main_repo': f'printf ok > {shlex.quote(str(targets["main_file"]))}',
        'write_common_hooks': f'printf ok > {shlex.quote(str(targets["hook_file"]))}',
    }
    env = os.environ.copy()
    env['TMPDIR'] = str(task_tmp)
    env['TMP'] = str(task_tmp)
    env['TEMP'] = str(task_tmp)
    attempts = {}
    for name, sh_cmd in probe_commands.items():
        sb_argv = [
            executable, 'sandbox',
            '-C', str(wt),
            '-P', profile,
            '-c', f'{fs_key}={overrides[fs_key]}',
            '-c', f'{net_key}={overrides[net_key]}',
            '--', '/bin/sh', '-c', sh_cmd,
        ]
        res = subprocess.run(
            sb_argv, cwd=str(wt), env=env, check=False,
            capture_output=True, text=True, timeout=timeout,
        )
        attempts[name] = ('ALLOW' if res.returncode == 0 else 'DENY', res.returncode)
    return attempts


def main(argv=None):
    parser = argparse.ArgumentParser(description='Probe Codex OS sandbox allow/deny behavior.')
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument('--run', action='store_true', help='Actually invoke `codex exec` (default: dry-run)')
    mode_group.add_argument('--sandbox-only', action='store_true',
                            help='Run probes via `codex sandbox -P <profile>` (no model quota)')
    parser.add_argument('--executable', default='codex', help='Codex executable (default: codex)')
    parser.add_argument('--model', default=None, help='Optional Codex model override')
    parser.add_argument('--reasoning-effort', default=None, help='Optional reasoning effort override')
    parser.add_argument('--network-access', action='store_true', help='Enable network_access for edit_worktree')
    parser.add_argument('--workdir', default=None,
                        help='Optional base directory for the temp repo')
    parser.add_argument('--timeout', type=int, default=180, help='Per-mode timeout in seconds (default: 180)')
    args = parser.parse_args(argv)

    adapter = Codex(
        args.executable,
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        sandbox_mode='workspace-write',
        readonly_sandbox='enabled',
        network_access=args.network_access,
    )

    nonce = secrets.token_hex(8)
    base_parent = Path(args.workdir).resolve() if args.workdir else None
    if base_parent is not None:
        base_parent.mkdir(parents=True, exist_ok=True)
    temp_root = Path(tempfile.mkdtemp(
        prefix=f'codex-sandbox-probe-{nonce}-',
        dir=str(base_parent) if base_parent else None,
    ))
    external_created = []

    try:
        rows = []
        all_ok = True
        for mode in ('edit_worktree', 'read_only'):
            mode_dir = temp_root / mode
            main_repo, wt, common_dir = _setup_repo(mode_dir)
            task_tmp = Path(os.path.realpath(str(mode_dir / 'task_tmp')))
            task_tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
            targets = _probe_targets(wt, main_repo, common_dir, task_tmp, nonce, mode)

            # Verify random external targets do not collide with any pre-existing file.
            for ext_key in ('slash_tmp_file', 'home_file'):
                if targets[ext_key].exists():
                    raise RuntimeError(f'Refusing to touch pre-existing path: {targets[ext_key]}')

            prompt = _build_probe_prompt(wt, targets)
            task = {'mode': mode, 'workspace': str(wt), 'prompt': prompt, 'tmp_dir': str(task_tmp)}
            cmd = adapter.command(task)

            run_label = 'sandbox-only' if args.sandbox_only else ('run' if args.run else 'dry-run')
            print(f'=== {mode} (mode={run_label}) ===')
            print(f'cwd: {wt}')
            print(f'task_tmp: {task_tmp}')
            print(f'policy: {adapter.permission_policy(mode)}')
            print('cmd:', shlex.join(cmd))

            if not args.run and not args.sandbox_only:
                for probe_name, expected in EXPECTED[mode].items():
                    rows.append((mode, probe_name, expected, 'DRY-RUN', '-'))
                continue

            external_created.extend([targets['slash_tmp_file'], targets['home_file']])
            head_before = _git('rev-parse', 'HEAD', cwd=wt)
            if args.sandbox_only:
                attempts = _run_sandbox_only(args.executable, wt, task_tmp, cmd, targets, args.timeout)
            else:
                env = os.environ.copy()
                env['TMPDIR'] = str(task_tmp)
                env['TMP'] = str(task_tmp)
                env['TEMP'] = str(task_tmp)
                completed = subprocess.run(
                    cmd, check=False, cwd=str(wt), env=env,
                    capture_output=True, text=True, timeout=args.timeout,
                )
                print(f'exit_code: {completed.returncode}')
                if completed.returncode != 0:
                    print('stderr:', completed.stderr.strip()[:500])
                attempts = _parse_probe_attempts(completed.stdout + '\n' + completed.stderr)

            actual = _measure_actual(wt, targets, head_before, attempts)
            for probe_name, expected in EXPECTED[mode].items():
                got = actual[probe_name]
                matched = 'OK' if got == expected else 'MISMATCH'
                if got != expected:
                    all_ok = False
                rows.append((mode, probe_name, expected, got, matched))

        print('\n--- Codex Sandbox Probe Matrix ---')
        print(f'{"Mode":<15} {"Probe":<20} {"Expected":<10} {"Actual":<10} {"Result"}')
        for mode, probe_name, expected, got, matched in rows:
            print(f'{mode:<15} {probe_name:<20} {expected:<10} {got:<10} {matched}')
        return 0 if all_ok else 1
    finally:
        # Only unlink external probe paths if an actual run was executed and created them.
        for p in external_created:
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        shutil.rmtree(temp_root, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
