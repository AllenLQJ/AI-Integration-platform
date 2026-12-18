"""Which code a Hub process runs, and whether the checkout has moved on since it started.

The daemon and the MCP server run straight from the source checkout and keep the
code they loaded until restarted, so a merge or branch switch leaves them stale.
`src_digest` hashes the package's Python sources: two processes, or a process and
the checkout, run the same code exactly when their digests match. The git commit
and dirty flag are for humans; the digest decides staleness.
"""
import hashlib
import os
import time
from pathlib import Path

from . import __version__

PACKAGE_DIR = Path(__file__).resolve().parent
# A source checkout keeps the package at <repo>/src/agent_hub.
REPO_DIR = PACKAGE_DIR.parents[1]


def src_digest(package_dir=PACKAGE_DIR):
    digest = hashlib.sha256()
    for path in sorted(package_dir.rglob('*.py')):
        if '__pycache__' in path.parts:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        digest.update(path.relative_to(package_dir).as_posix().encode() + b'\0' + data + b'\0')
    return digest.hexdigest()[:16]


def _git(repo, *args):
    from .workspaces import run_safe_git
    try:
        completed = run_safe_git(repo, *args, timeout=5)
    except Exception:
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


def source_state(package_dir=PACKAGE_DIR, repo=REPO_DIR):
    """Package version, source digest and, for a git checkout, commit and dirty flag of src/."""
    state = {'package': str(__version__), 'src_digest': src_digest(package_dir)}
    if (Path(repo) / '.git').exists():
        commit = _git(repo, 'rev-parse', '--short=12', 'HEAD')
        if commit:
            state['commit'] = commit
            changes = _git(repo, 'status', '--porcelain', '--', str(Path(package_dir).relative_to(repo)))
            if changes is not None:
                state['dirty'] = bool(changes)
    return state


def capture(package_dir=PACKAGE_DIR, repo=REPO_DIR):
    """Snapshot for this process, taken at start-up: what it has loaded."""
    return dict(source_state(package_dir, repo), pid=os.getpid(), started_at=round(time.time(), 3))


def compare(daemon=None, mcp=None, package_dir=PACKAGE_DIR, repo=REPO_DIR):
    """Current checkout next to the running processes; `stale` names those behind it."""
    checkout = source_state(package_dir, repo)
    report = {'checkout': checkout}
    stale = []
    for name, build in (('daemon', daemon), ('mcp', mcp)):
        if build is None:
            continue
        report[name] = build
        if not isinstance(build, dict) or build.get('src_digest') != checkout['src_digest']:
            stale.append(name)
    report['stale'] = stale
    if stale:
        report['hint'] = ('源码已变化：daemon 用 `agent-hub restart`（等在途任务结束后重启）；'
                          'MCP 需在客户端重连（Claude Code 中执行 /mcp）')
    return report


def preload_runtime_modules():
    """Import every daemon-side module now, from the code being started.

    Modules imported on first use load from whatever is on disk at that moment; after
    a branch switch, a running daemon would mix two versions of the code.
    """
    import importlib
    import pkgutil
    skip = {'agent_hub.__main__', 'agent_hub.mcp_server'}
    if os.name != 'nt':
        skip.add('agent_hub.windows_process')
    loaded = []
    for module in pkgutil.walk_packages([str(PACKAGE_DIR)], prefix='agent_hub.'):
        if module.name in skip:
            continue
        importlib.import_module(module.name)
        loaded.append(module.name)
    return loaded

