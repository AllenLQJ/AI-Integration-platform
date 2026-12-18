"""Controller check run for one commit of this repository: pinned SHA, CI-equivalent suites.

    .venv/bin/python scripts/check.py <SHA-or-ref> [--keep] [--tail N]

Creates a detached worktree outside the repository, verifies `git rev-parse HEAD`
equals the requested commit, then runs the same suites as CI:
  1. scripts/sync_skills.py --check
  2. PYTHONPATH=src <python> -m unittest discover -s tests
  3. node --test tests/frontend/*.mjs   (skipped with a note if node is missing)
Only the last lines of each step are printed, prefixed by the full SHA, so the
result can be archived next to the review. The worktree is removed unless
--keep. Exit code: 0 all passed, 1 a step failed, 2 setup error.
Uses the interpreter running this script; run it with the project .venv.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def git(*args, cwd=ROOT):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def run_step(name, argv, cwd, env_extra, tail, summary_prefixes=()):
    # Tests must never reach the developer's real Orca window.
    env = {k: v for k, v in os.environ.items() if not k.startswith('ORCA_')}
    env.update(env_extra)
    completed = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True)
    lines = (completed.stdout + completed.stderr).rstrip().splitlines()
    status = 'PASS' if completed.returncode == 0 else f'FAIL (exit {completed.returncode})'
    print(f'--- {name}: {status}')
    picked = [line for line in lines if line.startswith(summary_prefixes)] if summary_prefixes else []
    for line in picked or lines[-tail:]:
        print('    ' + line)
    return completed.returncode == 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run CI-equivalent checks on a pinned commit.')
    parser.add_argument('commit', help='SHA or ref to check')
    parser.add_argument('--keep', action='store_true', help='keep the detached worktree for inspection')
    parser.add_argument('--tail', type=int, default=4, help='lines of output to show per step')
    args = parser.parse_args(argv)
    try:
        sha = git('rev-parse', '--verify', args.commit + '^{commit}')
    except subprocess.CalledProcessError:
        print(f'unknown commit: {args.commit}', file=sys.stderr)
        return 2
    workdir = Path(tempfile.mkdtemp(prefix=f'agent-hub-check-{sha[:8]}-'))
    worktree = workdir / 'tree'
    try:
        git('worktree', 'add', '--detach', str(worktree), sha)
        actual = git('rev-parse', 'HEAD', cwd=worktree)
        if actual != sha:
            print(f'checkout mismatch: wanted {sha}, got {actual}', file=sys.stderr)
            return 2
        print(f'check {sha}  python={sys.executable}')
        steps = [
            ('skill mirrors', [sys.executable, 'scripts/sync_skills.py', '--check'], {}, ()),
            ('python unittest', [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'], {'PYTHONPATH': 'src'}, ()),
        ]
        frontend = sorted(str(p.relative_to(worktree)) for p in (worktree / 'tests' / 'frontend').glob('*.mjs'))
        node = shutil.which('node')
        if frontend and node:
            steps.append(('frontend node --test', [node, '--test', *frontend], {}, ('ℹ tests', 'ℹ pass', 'ℹ fail')))
        elif frontend:
            print('--- frontend node --test: SKIPPED (node not found)')
        results = [run_step(name, cmd, worktree, env, args.tail, pick) for name, cmd, env, pick in steps]
        ok = all(results)
        print(f'result {sha}: {"PASS" if ok else "FAIL"}')
        return 0 if ok else 1
    except subprocess.CalledProcessError as error:
        print(f'setup failed: {error.stderr.strip() or error}', file=sys.stderr)
        return 2
    finally:
        if args.keep and worktree.exists():
            print(f'kept worktree: {worktree}')
        elif worktree.exists():
            # Remove only our own worktree; never a repo-wide `git worktree prune`.
            removed = subprocess.run(['git', 'worktree', 'remove', '--force', str(worktree)],
                                     cwd=ROOT, capture_output=True, text=True)
            if removed.returncode == 0:
                shutil.rmtree(workdir, ignore_errors=True)
            else:
                print(f'warning: could not remove {worktree}: {removed.stderr.strip()}', file=sys.stderr)
        else:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
