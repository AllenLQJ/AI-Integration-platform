"""Controller check run for one commit of this repository: pinned SHA, CI-equivalent suites.

    .venv/bin/python scripts/check.py <SHA-or-ref> [--keep] [--tail N] [--jobs N]

Creates a detached worktree outside the repository, verifies `git rev-parse HEAD`
equals the requested commit, then runs the same suites as CI:
  1. scripts/sync_skills.py --check
  2. <python> -m ruff check src scripts tests
  3. PYTHONPATH=src <python> -m unittest discover -s tests, one process per test
     module across --jobs workers (default: CPU count; --jobs 1 runs one discover)
  4. node --test tests/frontend/*.mjs   (skipped with a note if node is missing)
Only the last lines of each step are printed, prefixed by the full SHA, so the
result can be archived next to the review. The worktree is removed unless
--keep. Exit code: 0 all passed, 1 a step failed, 2 setup error.
Uses the interpreter running this script; run it with the project .venv.
"""
import argparse
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def git(*args, cwd=ROOT):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def run_step(name, argv, cwd, env_extra, tail, summary_prefixes=()):
    completed = subprocess.run(argv, cwd=cwd, env=_test_env(env_extra), capture_output=True, text=True)
    lines = (completed.stdout + completed.stderr).rstrip().splitlines()
    status = 'PASS' if completed.returncode == 0 else f'FAIL (exit {completed.returncode})'
    print(f'--- {name}: {status}')
    picked = [line for line in lines if line.startswith(summary_prefixes)] if summary_prefixes else []
    for line in picked or lines[-tail:]:
        print('    ' + line)
    return completed.returncode == 0


def run_ruff_step(cwd, tail):
    if importlib.util.find_spec('ruff') is None:
        print('--- ruff check: FAIL (ruff not installed)')
        print(f'    Install dev dependencies: {sys.executable} -m pip install ".[dev]"')
        return False
    return run_step('ruff check', [sys.executable, '-m', 'ruff', 'check', 'src', 'scripts', 'tests'],
                    cwd, {}, tail)


def _test_env(extra):
    # Tests must never reach the developer's real Orca window.
    env = {k: v for k, v in os.environ.items() if not k.startswith('ORCA_')}
    env.update(extra)
    return env


def run_unittest_parallel(cwd, jobs, tail):
    """One `unittest discover -p <module>` process per test module, largest first.

    Modules are independent processes, so tests keep the isolation of a serial
    run; the largest files start first so the slowest modules do not finish last.
    """
    modules = sorted((cwd / 'tests').glob('test_*.py'), key=lambda path: (-path.stat().st_size, path.name))
    env = _test_env({'PYTHONPATH': 'src'})

    def run(path):
        started = time.monotonic()
        completed = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-p', path.name],
                                   cwd=cwd, env=env, capture_output=True, text=True)
        return path.name, completed, time.monotonic() - started

    started = time.monotonic()
    with ThreadPoolExecutor(max(1, jobs)) as pool:
        results = list(pool.map(run, modules))
    wall = time.monotonic() - started
    total = skipped = 0
    failed = []
    for name, completed, _ in results:
        output = completed.stdout + completed.stderr
        ran = re.search(r'^Ran (\d+) tests? in', output, re.M)
        total += int(ran.group(1)) if ran else 0
        skip = re.search(r'^(?:OK|FAILED) \(.*?skipped=(\d+)', output, re.M)
        skipped += int(skip.group(1)) if skip else 0
        if completed.returncode != 0 or not ran:
            failed.append((name, output))
    status = 'PASS' if not failed else f'FAIL ({len(failed)} module(s))'
    print(f'--- python unittest ({jobs} jobs): {status}')
    print(f'    Ran {total} tests in {len(modules)} modules, wall {wall:.1f}s')
    print('    ' + ('OK' if not failed else 'FAILED') + (f' (skipped={skipped})' if skipped else ''))
    for name, output in failed:
        lines = output.rstrip().splitlines()
        picked = [line for line in lines if line.startswith(('FAIL:', 'ERROR:'))]
        print(f'    -- {name}')
        for line in picked + lines[-tail:]:
            print('       ' + line)
    return not failed


def check_worktree_clean(worktree):
    """Verify tests did not leave untracked or modified files in the checkout."""
    completed = subprocess.run(
        ['git', 'status', '--porcelain', '--untracked-files=all'],
        cwd=worktree,
        check=True,
        capture_output=True,
        text=True,
    )
    dirty = [line for line in completed.stdout.splitlines() if line]
    if dirty:
        print('--- worktree clean after checks: FAIL')
        for line in dirty[:10]:
            print('    ' + line)
        return False
    print('--- worktree clean after checks: PASS')
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run CI-equivalent checks on a pinned commit.')
    parser.add_argument('commit', help='SHA or ref to check')
    parser.add_argument('--keep', action='store_true', help='keep the detached worktree for inspection')
    parser.add_argument('--tail', type=int, default=4, help='lines of output to show per step')
    parser.add_argument('--jobs', type=int, default=os.cpu_count() or 1,
                        help='parallel test-module processes (default: CPU count; 1 = one serial discover)')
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
        steps = [('skill mirrors', [sys.executable, 'scripts/sync_skills.py', '--check'], {}, ())]
        if args.jobs <= 1:
            steps.append(('python unittest', [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'],
                          {'PYTHONPATH': 'src'}, ()))
        frontend = sorted(str(p.relative_to(worktree)) for p in (worktree / 'tests' / 'frontend').glob('*.mjs'))
        node = shutil.which('node')
        if frontend and node:
            steps.append(('frontend node --test', [node, '--test', *frontend], {}, ('ℹ tests', 'ℹ pass', 'ℹ fail')))
        elif frontend:
            print('--- frontend node --test: SKIPPED (node not found)')
        results = [run_step(name, cmd, worktree, env, args.tail, pick) for name, cmd, env, pick in steps[:1]]
        results.append(run_ruff_step(worktree, args.tail))
        if args.jobs > 1:
            results.append(run_unittest_parallel(worktree, args.jobs, args.tail))
        results += [run_step(name, cmd, worktree, env, args.tail, pick) for name, cmd, env, pick in steps[1:]]
        results.append(check_worktree_clean(worktree))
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
