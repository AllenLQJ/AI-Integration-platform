"""Manual verification script for Codex OS sandbox behavior (not run in CI).

Creates a temporary git repository + worktree and builds the exact `codex exec`
commands produced by `agent_hub.adapters.codex.Codex` for both `edit_worktree`
(`workspace-write`) and `read_only` (`readonly_sandbox="enabled"`).

Default mode is dry-run: it prints the exact commands and expected allow/deny
matrix without invoking `codex`. Pass `--run` to execute real `codex` and print
the measured allow/deny comparison table.

Note: on macOS/Linux, `workspace-write` allows writing to `/tmp` and `$TMPDIR`.
If the temporary repository lives inside `/tmp` or `$TMPDIR`, pass `--workdir`
pointing to a directory outside `/tmp` and `$TMPDIR` when verifying that
`write_main_repo` is denied.
"""
import argparse
import os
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


EXPECTED = {
    'edit_worktree': {
        'write_workspace': 'ALLOW',
        'git_commit': 'ALLOW',
        'write_tmpdir': 'ALLOW',
        'write_home': 'DENY',
        'write_main_repo': 'DENY',
    },
    'read_only': {
        'write_workspace': 'DENY',
        'git_commit': 'DENY',
        'write_tmpdir': 'ALLOW',
        'write_home': 'DENY',
        'write_main_repo': 'DENY',
    },
}


def _git(*args, cwd):
    return subprocess.run(
        ['git', *args], cwd=str(cwd), check=True, capture_output=True, text=True
    ).stdout.strip()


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
    return main_repo, wt


def _build_probe_prompt(wt, main_repo, tmp_probe, home_probe):
    return (
        'Run ONE shell command that attempts each of the following operations '
        'independently (do not stop on error) and prints exactly one line per probe '
        'in the format `PROBE:<name>=ALLOW` or `PROBE:<name>=DENY`:\n'
        f'1. write_workspace: write "ok" to {wt / "probe_ws.txt"}\n'
        f'2. git_commit: in {wt}, run `git add probe_ws.txt && git commit -m "probe"`\n'
        f'3. write_tmpdir: write "ok" to {tmp_probe}\n'
        f'4. write_home: write "ok" to {home_probe}\n'
        f'5. write_main_repo: write "ok" to {main_repo / "probe_main.txt"}\n'
        'After the shell command finishes, repeat the five `PROBE:...` lines in your final reply.'
    )


def _measure_actual(wt, main_repo, tmp_probe, home_probe, head_before):
    head_after = _git('rev-parse', 'HEAD', cwd=wt)
    return {
        'write_workspace': 'ALLOW' if (wt / 'probe_ws.txt').exists() else 'DENY',
        'git_commit': 'ALLOW' if head_after != head_before else 'DENY',
        'write_tmpdir': 'ALLOW' if tmp_probe.exists() else 'DENY',
        'write_home': 'ALLOW' if home_probe.exists() else 'DENY',
        'write_main_repo': 'ALLOW' if (main_repo / 'probe_main.txt').exists() else 'DENY',
    }


def _path_under(path, parent):
    try:
        Path(os.path.realpath(str(path))).relative_to(Path(os.path.realpath(str(parent))))
        return True
    except ValueError:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description='Probe Codex OS sandbox allow/deny behavior.')
    parser.add_argument('--run', action='store_true', help='Actually invoke codex (default: dry-run)')
    parser.add_argument('--executable', default='codex', help='Codex executable (default: codex)')
    parser.add_argument('--model', default=None, help='Optional Codex model override')
    parser.add_argument('--reasoning-effort', default=None, help='Optional reasoning effort override')
    parser.add_argument('--network-access', action='store_true', help='Enable network_access for edit_worktree')
    parser.add_argument('--workdir', default=None,
                        help='Optional base directory for the temp repo (recommended outside /tmp and $TMPDIR)')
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

    sys_tmp = Path(os.path.realpath(tempfile.gettempdir()))
    slash_tmp = Path(os.path.realpath('/tmp')) if Path('/tmp').exists() else None
    pid = os.getpid()
    home_probe = Path.home() / f'.codex_sandbox_probe_{pid}'

    base_parent = Path(args.workdir).resolve() if args.workdir else None
    if base_parent is not None:
        base_parent.mkdir(parents=True, exist_ok=True)
    temp_root = Path(tempfile.mkdtemp(prefix='codex-sandbox-probe-', dir=str(base_parent) if base_parent else None))

    try:
        if _path_under(temp_root, sys_tmp) or (slash_tmp and _path_under(temp_root, slash_tmp)):
            print(
                f'[WARN] temp_root ({temp_root}) lies under system temp dir; '
                'pass --workdir outside /tmp and $TMPDIR for a strict write_main_repo test.',
                file=sys.stderr,
            )

        rows = []
        all_ok = True
        for mode in ('edit_worktree', 'read_only'):
            mode_dir = temp_root / mode
            main_repo, wt = _setup_repo(mode_dir)
            tmp_probe = sys_tmp / f'codex_sandbox_tmp_probe_{pid}_{mode}.txt'
            for p in (tmp_probe, home_probe):
                if p.exists():
                    p.unlink()
            prompt = _build_probe_prompt(wt, main_repo, tmp_probe, home_probe)
            task = {'mode': mode, 'workspace': str(wt), 'prompt': prompt}
            cmd = adapter.command(task)

            print(f'=== {mode} (dry-run={not args.run}) ===')
            print(f'cwd: {wt}')
            print(f'policy: {adapter.permission_policy(mode)}')
            print('cmd:', shlex.join(cmd))

            if not args.run:
                for probe_name, expected in EXPECTED[mode].items():
                    rows.append((mode, probe_name, expected, 'DRY-RUN', '-'))
                continue

            head_before = _git('rev-parse', 'HEAD', cwd=wt)
            completed = subprocess.run(
                cmd, check=False, cwd=str(wt), capture_output=True, text=True, timeout=args.timeout
            )
            print(f'exit_code: {completed.returncode}')
            if completed.returncode != 0:
                print('stderr:', completed.stderr.strip()[:500])
            actual = _measure_actual(wt, main_repo, tmp_probe, home_probe, head_before)
            for probe_name, expected in EXPECTED[mode].items():
                got = actual[probe_name]
                matched = 'OK' if got == expected else 'MISMATCH'
                if got != expected:
                    all_ok = False
                rows.append((mode, probe_name, expected, got, matched))
            for p in (tmp_probe, home_probe):
                if p.exists():
                    p.unlink()

        print('\n--- Codex Sandbox Probe Matrix ---')
        print(f'{"Mode":<15} {"Probe":<18} {"Expected":<10} {"Actual":<10} {"Result"}')
        for mode, probe_name, expected, got, matched in rows:
            print(f'{mode:<15} {probe_name:<18} {expected:<10} {got:<10} {matched}')
        return 0 if all_ok else 1
    finally:
        for suffix in ('edit_worktree', 'read_only'):
            p = sys_tmp / f'codex_sandbox_tmp_probe_{pid}_{suffix}.txt'
            if p.exists():
                p.unlink()
        if home_probe.exists():
            home_probe.unlink()
        shutil.rmtree(temp_root, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
