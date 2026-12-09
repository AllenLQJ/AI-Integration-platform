"""macOS Seatbelt (sandbox-exec / SBPL) profile generation and command wrapping.

Designed as a reusable module so any Hub executor on macOS can wrap its child
process in a default-deny-write, default-allow-read Seatbelt sandbox.
"""
import hashlib
import os
import sys
import tempfile
from pathlib import Path

from .models import HubError

SANDBOX_EXEC = '/usr/bin/sandbox-exec'

DEFAULT_DENY_READ_SUBPATHS = (
    '.ssh',
    '.aws',
    '.gnupg',
)

DEFAULT_DEVICE_RULES = (
    '(literal "/dev/null")',
    '(literal "/dev/ptmx")',
    '(regex #"^/dev/tty.*")',
    '(subpath "/dev/fd")',
)


def seatbelt_available(*, platform=None, sandbox_exec=SANDBOX_EXEC):
    """Return True when macOS Seatbelt (/usr/bin/sandbox-exec) is available."""
    plat = sys.platform if platform is None else platform
    return plat == 'darwin' and Path(sandbox_exec).is_file()


def seatbelt_unavailable_reason(*, platform=None, sandbox_exec=SANDBOX_EXEC):
    """Return a human-readable reason why Seatbelt is unavailable, or None."""
    plat = sys.platform if platform is None else platform
    if plat != 'darwin':
        return f'non-macOS platform ({plat})'
    if not Path(sandbox_exec).is_file():
        return f'{sandbox_exec} not found'
    return None


def darwin_user_temp_dir():
    """Return the macOS per-user temp dir (DARWIN_USER_TEMP_DIR), falling back to tempfile."""
    base = ''
    try:
        base = os.confstr('CS_DARWIN_USER_TEMP_DIR') or ''
    except ValueError:
        # CPython's confstr_names omits this key; Darwin libc still serves 65537.
        try:
            base = os.confstr(65537) or ''
        except (AttributeError, OSError, ValueError):
            base = ''
    except (AttributeError, OSError):
        base = ''
    return base or tempfile.gettempdir()


def task_tmpdir_path(namespace, key, *, base_dir=None, create=False):
    """Return a per-task temp directory path under the macOS user temp dir."""
    safe_key = hashlib.sha256(str(key).encode('utf-8')).hexdigest()[:32]
    root = Path(base_dir) if base_dir is not None else Path(darwin_user_temp_dir())
    path = root / namespace / safe_key
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            path.chmod(0o700)
        except OSError:
            pass
    return Path(os.path.realpath(str(path)))


def _canonical_path(path):
    text = str(path)
    if not text or '\x00' in text or '\n' in text or '\r' in text:
        raise HubError('INVALID_WORKSPACE', 'Seatbelt path contains invalid control characters')
    return os.path.realpath(text)


def _sbpl_quote(value):
    text = str(value)
    if '\x00' in text or '\n' in text or '\r' in text:
        raise HubError('INVALID_WORKSPACE', 'Seatbelt value contains invalid control characters')
    escaped = text.replace('\\', '\\\\').replace('"', '\\"')
    return f'"{escaped}"'


def _validate_branch_name(branch):
    if not isinstance(branch, str) or not branch:
        raise HubError('INVALID_WORKSPACE', 'Seatbelt git branch must be a non-empty string')
    if (
        branch.startswith('/')
        or branch.endswith('/')
        or '//' in branch
        or '\\' in branch
        or '\x00' in branch
        or '\n' in branch
        or '\r' in branch
    ):
        raise HubError('INVALID_WORKSPACE', f'Unsafe Seatbelt git branch name: {branch!r}')
    parts = branch.split('/')
    if any(part in {'', '.', '..'} for part in parts):
        raise HubError('INVALID_WORKSPACE', f'Unsafe Seatbelt git branch name: {branch!r}')
    return parts


def _read_single_line(path):
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    if b'\x00' in raw:
        return None
    if raw.endswith(b'\r\n'):
        raw = raw[:-2]
    elif raw.endswith(b'\n'):
        raw = raw[:-1]
    if b'\n' in raw or b'\r' in raw:
        return None
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return None


def resolve_git_context(workspace, *, gitdir=None, commondir=None, branch=None):
    """Resolve (gitdir, commondir, branch) for a git repo or linked worktree.

    Explicitly provided values (e.g. Hub-verified fields on a task dict) take
    precedence. Otherwise, inspects ``<workspace>/.git`` without spawning git.
    Returns None if *workspace* is not a git repository and no git paths were given.
    """
    ws = Path(_canonical_path(workspace))
    resolved_gitdir = _canonical_path(gitdir) if gitdir else None
    resolved_common = _canonical_path(commondir) if commondir else None
    resolved_branch = branch if isinstance(branch, str) and branch else None

    if resolved_gitdir is None:
        dot_git = ws / '.git'
        if dot_git.is_file():
            line = _read_single_line(dot_git)
            if line and line.startswith('gitdir: '):
                target = line[len('gitdir: '):]
                candidate = Path(target)
                if not candidate.is_absolute():
                    candidate = ws / candidate
                resolved_gitdir = _canonical_path(candidate)
        elif dot_git.is_dir():
            resolved_gitdir = _canonical_path(dot_git)

    if resolved_gitdir is None and resolved_common is None:
        return None

    if resolved_common is None and resolved_gitdir is not None:
        commondir_file = Path(resolved_gitdir) / 'commondir'
        if commondir_file.is_file():
            rel = _read_single_line(commondir_file)
            if rel:
                candidate = Path(rel)
                if not candidate.is_absolute():
                    candidate = Path(resolved_gitdir) / candidate
                resolved_common = _canonical_path(candidate)
        if resolved_common is None:
            resolved_common = resolved_gitdir

    if resolved_branch is None and resolved_gitdir is not None:
        head_line = _read_single_line(Path(resolved_gitdir) / 'HEAD')
        if head_line and head_line.startswith('ref: refs/heads/'):
            resolved_branch = head_line[len('ref: refs/heads/'):]

    return {
        'gitdir': resolved_gitdir,
        'commondir': resolved_common,
        'branch': resolved_branch,
    }


def _parent_dir_literals(base_dir, parts):
    """Return literal paths for each parent directory component leading to *parts*."""
    literals = []
    current = base_dir
    for part in parts[:-1]:
        current = os.path.join(current, part)
        literals.append(current)
    return literals


def build_seatbelt_profile(
    *,
    workspace,
    tmpdir,
    workspace_writable=True,
    extra_write_subpaths=(),
    git_context=None,
    home_dir=None,
    deny_read_subpaths=None,
):
    """Generate a macOS Seatbelt SBPL profile string.

    Policy:
      - ``(allow default)`` (reads and network remain allowed by default).
      - ``(deny file-write* (subpath "/"))`` (all writes denied by default).
      - Selective ``(allow file-write* ...)`` for workspace (when writable),
        per-task tmpdir, necessary ``/dev/*`` devices, executor state/cache
        directories, and minimal git worktree/object paths.
      - Explicit ``(deny file-write* ...)`` (placed AFTER broad allows, since
        SBPL evaluates last-matching-rule-wins) for ``<common>/config``,
        ``<common>/hooks``, ``<common>/info``, ``<common>/packed-refs``,
        ``<common>/refs/heads``, ``<common>/logs/refs/heads``, worktree pointer
        files, and worktree-local config files.
      - Final targeted ``(allow file-write* ...)`` ONLY for the task's own
        branch ref and reflog literals (and intermediate dir literals for mkdir
        when refs are packed).
      - Explicit ``(deny file-read* ...)`` for sensitive home directories
        (``~/.ssh``, ``~/.aws``, ``~/.gnupg`` by default).
    """
    ws_real = _canonical_path(workspace)
    tmp_real = _canonical_path(tmpdir)
    home_real = _canonical_path(home_dir if home_dir is not None else Path.home())

    lines = [
        '(version 1)',
        '(allow default)',
        '(deny file-write* (subpath "/"))',
    ]

    # 1. Broad allowed write locations.
    allow_rules = []
    if workspace_writable:
        allow_rules.append(f'(subpath {_sbpl_quote(ws_real)})')
    allow_rules.append(f'(subpath {_sbpl_quote(tmp_real)})')
    allow_rules.extend(DEFAULT_DEVICE_RULES)

    seen_extra = set()
    for extra in extra_write_subpaths:
        real_extra = _canonical_path(extra)
        if real_extra not in seen_extra:
            seen_extra.add(real_extra)
            allow_rules.append(f'(subpath {_sbpl_quote(real_extra)})')

    gitdir = None
    commondir = None
    branch = None
    if git_context:
        gitdir = _canonical_path(git_context['gitdir']) if git_context.get('gitdir') else None
        commondir = _canonical_path(git_context['commondir']) if git_context.get('commondir') else None
        branch = git_context.get('branch') or None

    if workspace_writable and git_context:
        if gitdir and gitdir != commondir:
            allow_rules.append(f'(subpath {_sbpl_quote(gitdir)})')
        if commondir:
            allow_rules.append(f'(subpath {_sbpl_quote(os.path.join(commondir, "objects"))})')

    lines.append('(allow file-write*')
    for rule in allow_rules:
        lines.append(f'  {rule}')
    lines.append(')')

    # 2. Explicit git metadata/config/hooks/info/ref denials (AFTER broad allows).
    deny_write_rules = []
    if commondir:
        deny_write_rules.extend([
            f'(subpath {_sbpl_quote(os.path.join(commondir, "config"))})',
            f'(literal {_sbpl_quote(os.path.join(commondir, "config.lock"))})',
            f'(subpath {_sbpl_quote(os.path.join(commondir, "hooks"))})',
            f'(subpath {_sbpl_quote(os.path.join(commondir, "info"))})',
            f'(literal {_sbpl_quote(os.path.join(commondir, "packed-refs"))})',
            f'(literal {_sbpl_quote(os.path.join(commondir, "packed-refs.lock"))})',
            f'(subpath {_sbpl_quote(os.path.join(commondir, "refs", "heads"))})',
            f'(subpath {_sbpl_quote(os.path.join(commondir, "logs", "refs", "heads"))})',
        ])
    if gitdir and gitdir != commondir:
        deny_write_rules.extend([
            f'(literal {_sbpl_quote(os.path.join(ws_real, ".git"))})',
            f'(subpath {_sbpl_quote(os.path.join(gitdir, "config"))})',
            f'(literal {_sbpl_quote(os.path.join(gitdir, "config.lock"))})',
            f'(subpath {_sbpl_quote(os.path.join(gitdir, "config.worktree"))})',
            f'(literal {_sbpl_quote(os.path.join(gitdir, "config.worktree.lock"))})',
            f'(subpath {_sbpl_quote(os.path.join(gitdir, "commondir"))})',
            f'(subpath {_sbpl_quote(os.path.join(gitdir, "gitdir"))})',
        ])

    if deny_write_rules:
        lines.append('(deny file-write*')
        for rule in deny_write_rules:
            lines.append(f'  {rule}')
        lines.append(')')

    # 3. Re-allow ONLY the task's own branch ref and reflog (AFTER refs/heads deny).
    if workspace_writable and commondir and branch:
        parts = _validate_branch_name(branch)
        refs_heads = os.path.join(commondir, 'refs', 'heads')
        logs_root = os.path.join(commondir, 'logs')
        logs_refs = os.path.join(logs_root, 'refs')
        logs_heads = os.path.join(logs_refs, 'heads')
        ref_file = os.path.join(refs_heads, *parts)
        log_file = os.path.join(logs_heads, *parts)

        branch_allow = []
        for parent in _parent_dir_literals(refs_heads, parts):
            branch_allow.append(f'(literal {_sbpl_quote(parent)})')
        branch_allow.append(f'(literal {_sbpl_quote(ref_file)})')
        branch_allow.append(f'(literal {_sbpl_quote(ref_file + ".lock")})')

        branch_allow.append(f'(literal {_sbpl_quote(logs_root)})')
        branch_allow.append(f'(literal {_sbpl_quote(logs_refs)})')
        branch_allow.append(f'(literal {_sbpl_quote(logs_heads)})')
        for parent in _parent_dir_literals(logs_heads, parts):
            branch_allow.append(f'(literal {_sbpl_quote(parent)})')
        branch_allow.append(f'(literal {_sbpl_quote(log_file)})')
        branch_allow.append(f'(literal {_sbpl_quote(log_file + ".lock")})')

        lines.append('(allow file-write*')
        for rule in branch_allow:
            lines.append(f'  {rule}')
        lines.append(')')

    # 4. Sensitive read denials.
    if deny_read_subpaths is None:
        read_targets = [os.path.join(home_real, rel) for rel in DEFAULT_DENY_READ_SUBPATHS]
    else:
        read_targets = [_canonical_path(p) for p in deny_read_subpaths]

    if read_targets:
        lines.append('(deny file-read*')
        for target in read_targets:
            lines.append(f'  (subpath {_sbpl_quote(target)})')
        lines.append(')')

    return '\n'.join(lines) + '\n'


def wrap_command(argv, profile, *, sandbox_exec=SANDBOX_EXEC):
    """Wrap *argv* with ``/usr/bin/sandbox-exec -p <profile> -- <argv...>``."""
    return [sandbox_exec, '-p', profile, '--', *argv]
