"""Which code a Hub process runs, and whether the checkout has moved on since it started.

The daemon and the MCP server run straight from the source checkout and keep the
code they loaded until restarted, so a merge or branch switch leaves them stale.
`src_digest` hashes the package's Python sources: two processes, or a process and
the checkout, run the same code exactly when their digests match. The git commit
and dirty flag are for humans; the digest decides staleness.

The daemon loads every module at start, so its digest is compared whole. The MCP
server loads only the client side; it is stale only when a module it has loaded
changed, so a daemon-only change does not ask for an MCP reconnect.
"""
import hashlib
import os
import sys
import time
from pathlib import Path

from . import __version__

PACKAGE_DIR = Path(__file__).resolve().parent
# A source checkout keeps the package at <repo>/src/agent_hub.
REPO_DIR = PACKAGE_DIR.parents[1]
# Per-file hashes taken by capture() in this process: the code it started from.
_captured = {}


def _sha(path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def file_hashes(package_dir=PACKAGE_DIR):
    hashes = {}
    for path in sorted(Path(package_dir).rglob('*.py')):
        if '__pycache__' in path.parts:
            continue
        value = _sha(path)
        if value:
            hashes[path.relative_to(package_dir).as_posix()] = value
    return hashes


def src_digest(package_dir=PACKAGE_DIR, hashes=None):
    hashes = file_hashes(package_dir) if hashes is None else hashes
    digest = hashlib.sha256()
    for name, value in sorted(hashes.items()):
        digest.update(name.encode() + b'\0' + value.encode() + b'\0')
    return digest.hexdigest()[:16]


def _git(repo, *args):
    from .workspaces import run_safe_git
    try:
        completed = run_safe_git(repo, *args, timeout=5)
    except Exception:
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


def source_state(package_dir=PACKAGE_DIR, repo=REPO_DIR, hashes=None):
    """Package version, source digest and, for a git checkout, commit and dirty flag of src/."""
    state = {'package': str(__version__), 'src_digest': src_digest(package_dir, hashes)}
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
    hashes = file_hashes(package_dir)
    _captured.clear()
    _captured.update(pid=os.getpid(), package_dir=Path(package_dir).resolve(), hashes=hashes)
    return dict(source_state(package_dir, repo, hashes), pid=os.getpid(), started_at=round(time.time(), 3))


def changed_loaded_modules(loaded=None):
    """Sources of modules this process imported that differ from when capture() ran here."""
    if _captured.get('pid') != os.getpid():
        return None
    root, start = _captured['package_dir'], _captured['hashes']
    if loaded is None:
        package = __name__.partition('.')[0]
        loaded = {name: module for name, module in list(sys.modules.items())
                  if name == package or name.startswith(package + '.')}
    changed = set()
    for module in loaded.values():
        path = getattr(module, '__file__', None)
        if not path:
            continue
        try:
            name = Path(path).resolve().relative_to(root).as_posix()
        except ValueError:
            continue
        if _sha(root / name) != start.get(name):
            changed.add(name)
    return sorted(changed)


def compare(daemon=None, mcp=None, package_dir=PACKAGE_DIR, repo=REPO_DIR, loaded=None):
    """Current checkout next to the running processes; `stale` names those behind it.

    The MCP build of this very process is judged by the modules it has loaded (`loaded`
    overrides sys.modules); a daemon, or another process's build, by the whole digest.
    """
    checkout = source_state(package_dir, repo)
    report = {'checkout': checkout}
    stale = []
    for name, build in (('daemon', daemon), ('mcp', mcp)):
        if build is None:
            continue
        report[name] = build
        changed = (changed_loaded_modules(loaded)
                   if name == 'mcp' and isinstance(build, dict) and build.get('pid') == os.getpid() else None)
        if changed is not None:
            if changed:
                stale.append(name)
                report[name] = dict(build, changed=changed[:10])
        elif not isinstance(build, dict) or build.get('src_digest') != checkout['src_digest']:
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

