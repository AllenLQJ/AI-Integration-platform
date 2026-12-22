"""macOS Seatbelt (sandbox-exec / SBPL) profile generation and command wrapping.

Designed as a reusable module so any Hub executor on macOS can wrap its child
process in a default-deny-write, default-allow-read Seatbelt sandbox.
"""
import hashlib
import os
import shutil
import stat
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

_PRIVATE_PREFIX_ROOTS = ('/tmp', '/var', '/etc')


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


class ManagedTmpdir:
    """Exclusively created per-task temp directory with lstat-verified cleanup."""

    def __init__(self, path, st_dev, st_ino):
        self.path = Path(path)
        self.st_dev = st_dev
        self.st_ino = st_ino

    def __fspath__(self):
        return str(self.path)

    def __str__(self):
        return str(self.path)

    def cleanup(self):
        return cleanup_task_tmpdir(self)


def _validate_namespace(namespace):
    if (
        not isinstance(namespace, str)
        or not namespace
        or '/' in namespace
        or '\\' in namespace
        or namespace in {'.', '..'}
        or '\x00' in namespace
    ):
        raise HubError('SANDBOX_UNAVAILABLE', f'Invalid Seatbelt tmpdir namespace: {namespace!r}')


def _ensure_private_parent_dir(parent_path):
    """Ensure *parent_path* is an existing 0o700 directory owned by current user and not a symlink."""
    parent = Path(parent_path)
    try:
        st = os.lstat(parent)
    except FileNotFoundError:
        try:
            os.makedirs(parent.parent, exist_ok=True)
            try:
                os.mkdir(parent, 0o700)
            except FileExistsError:
                pass
            st = os.lstat(parent)
        except OSError as error:
            raise HubError('SANDBOX_UNAVAILABLE', f'Failed to prepare Seatbelt tmpdir parent: {error}') from None
    except OSError as error:
        raise HubError('SANDBOX_UNAVAILABLE', f'Failed to inspect Seatbelt tmpdir parent: {error}') from None

    if stat.S_ISLNK(st.st_mode):
        raise HubError('SANDBOX_UNAVAILABLE', f'Seatbelt tmpdir parent must not be a symlink: {parent}')
    if not stat.S_ISDIR(st.st_mode):
        raise HubError('SANDBOX_UNAVAILABLE', f'Seatbelt tmpdir parent is not a directory: {parent}')
    if hasattr(os, 'getuid') and st.st_uid != os.getuid():
        raise HubError('SANDBOX_UNAVAILABLE', f'Seatbelt tmpdir parent is not owned by current user: {parent}')
    if stat.S_IMODE(st.st_mode) != 0o700:
        try:
            os.chmod(parent, 0o700)
            st = os.lstat(parent)
        except OSError as error:
            raise HubError('SANDBOX_UNAVAILABLE', f'Failed to tighten Seatbelt tmpdir parent permissions: {error}') from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
            raise HubError('SANDBOX_UNAVAILABLE', f'Seatbelt tmpdir parent permissions are unsafe: {parent}')
    return Path(os.path.realpath(str(parent)))


def create_task_tmpdir(namespace, *, prefix='task-', base_dir=None):
    """Exclusively create a per-task 0o700 temp dir under a verified private parent."""
    _validate_namespace(namespace)
    root = Path(base_dir) if base_dir is not None else Path(darwin_user_temp_dir())
    parent = _ensure_private_parent_dir(root / namespace)
    try:
        created = Path(tempfile.mkdtemp(prefix=prefix, dir=str(parent)))
        os.chmod(created, 0o700)
        st = os.lstat(created)
    except OSError as error:
        raise HubError('SANDBOX_UNAVAILABLE', f'Failed to create Seatbelt task tmpdir: {error}') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise HubError('SANDBOX_UNAVAILABLE', f'Created Seatbelt task tmpdir is not a directory: {created}')
    if hasattr(os, 'getuid') and st.st_uid != os.getuid():
        raise HubError('SANDBOX_UNAVAILABLE', f'Created Seatbelt task tmpdir has unexpected owner: {created}')
    return ManagedTmpdir(created, st.st_dev, st.st_ino)


def cleanup_task_tmpdir(managed):
    """Remove *managed* only if lstat confirms it is still the same non-symlink directory."""
    try:
        st = os.lstat(managed.path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    if st.st_dev != managed.st_dev or st.st_ino != managed.st_ino:
        return False
    if hasattr(os, 'getuid') and st.st_uid != os.getuid():
        return False
    shutil.rmtree(managed.path, ignore_errors=True)
    return True


def task_tmpdir_path(namespace, key, *, base_dir=None, create=False):
    """Return a deterministic per-task temp dir preview path under the macOS user temp dir.

    For actual task execution, prefer :func:`create_task_tmpdir` which exclusively
    creates a fresh ``mkdtemp`` directory and returns a :class:`ManagedTmpdir`.
    """
    _validate_namespace(namespace)
    safe_key = hashlib.sha256(str(key).encode('utf-8')).hexdigest()[:32]
    root = Path(base_dir) if base_dir is not None else Path(darwin_user_temp_dir())
    if create:
        parent = _ensure_private_parent_dir(root / namespace)
        path = parent / safe_key
        path.mkdir(mode=0o700, exist_ok=True)
        try:
            path.chmod(0o700)
        except OSError:
            pass
        return Path(os.path.realpath(str(path)))
    return Path(os.path.realpath(str(root / namespace / safe_key)))


def _validate_path_text(path):
    text = str(path)
    if not text or '\x00' in text or '\n' in text or '\r' in text:
        raise HubError('INVALID_WORKSPACE', 'Seatbelt path contains invalid control characters')
    return text


def _canonical_path(path):
    return os.path.realpath(_validate_path_text(path))


def _private_alias(norm_path):
    """Return the /private-prefixed or stripped macOS alias for /tmp, /var, /etc paths."""
    for root in _PRIVATE_PREFIX_ROOTS:
        if norm_path == root or norm_path.startswith(root + '/'):
            return '/private' + norm_path
        priv_root = '/private' + root
        if norm_path == priv_root or norm_path.startswith(priv_root + '/'):
            return norm_path[len('/private'):]
    return None


def _path_variants(path):
    """Return deduplicated canonical, normalized, and /private-alias forms of *path*."""
    text = _validate_path_text(path)
    norm = os.path.normpath(os.path.abspath(text))
    real = os.path.realpath(norm)
    variants = []
    for base in (real, norm):
        if base not in variants:
            variants.append(base)
        alias = _private_alias(base)
        if alias and alias not in variants:
            variants.append(alias)
    return variants


def _unique_variants(paths):
    seen = set()
    result = []
    for path in paths:
        for variant in _path_variants(path):
            if variant not in seen:
                seen.add(variant)
                result.append(variant)
    return result


def _path_under_root(path, root):
    """True when *path* is *root* or a child, also accepting the macOS /private alias of *root*."""
    path = os.path.normpath(path)
    root = os.path.normpath(root)
    bases = [root]
    alias = _private_alias(root)
    if alias:
        bases.append(os.path.normpath(alias))
    return any(path == base or path.startswith(base + os.sep) for base in bases)


def validated_lexical_allow_path(path, *, root, kind):
    """Return the normalized path to allow, never a symlink target.

    ``kind='dir'`` must already exist, must not be a symlink, and must be owned
    by the current user. ``kind='file'`` may be absent; if present it must not
    be a symlink and ``st_nlink`` must be 1. ``realpath`` must stay under *root*.
    """
    if kind not in {'dir', 'file'}:
        raise HubError('SANDBOX_UNAVAILABLE', f'Invalid agy state path kind: {kind!r}')
    text = os.path.normpath(os.path.abspath(_validate_path_text(path)))
    root_text = os.path.normpath(os.path.abspath(_validate_path_text(root)))
    try:
        st = os.lstat(text)
    except FileNotFoundError:
        if kind == 'file':
            real = os.path.realpath(text)
            if not _path_under_root(real, root_text):
                raise HubError(
                    'SANDBOX_UNAVAILABLE',
                    f'Agy state path realpath escapes antigravity-cli: {text} -> {real}',
                ) from None
            return text
        raise HubError('SANDBOX_UNAVAILABLE', f'Agy state directory does not exist: {text}') from None
    except OSError as error:
        raise HubError('SANDBOX_UNAVAILABLE', f'Failed to lstat agy state path: {text}: {error}') from None

    if stat.S_ISLNK(st.st_mode):
        raise HubError('SANDBOX_UNAVAILABLE', f'Agy state path must not be a symlink: {text}')
    if kind == 'dir':
        if not stat.S_ISDIR(st.st_mode):
            raise HubError('SANDBOX_UNAVAILABLE', f'Agy state path is not a directory: {text}')
        if hasattr(os, 'getuid') and st.st_uid != os.getuid():
            raise HubError(
                'SANDBOX_UNAVAILABLE',
                f'Agy state directory is not owned by current user: {text}',
            )
    else:
        if not stat.S_ISREG(st.st_mode):
            raise HubError('SANDBOX_UNAVAILABLE', f'Agy summary file is not a regular file: {text}')
        if st.st_nlink != 1:
            raise HubError(
                'SANDBOX_UNAVAILABLE',
                f'Agy summary file has extra hard links (nlink={st.st_nlink}): {text}',
            )
    real = os.path.realpath(text)
    if not _path_under_root(real, root_text):
        raise HubError(
            'SANDBOX_UNAVAILABLE',
            f'Agy state path realpath escapes antigravity-cli: {text} -> {real}',
        )
    return text


def reject_preexisting_hardlinks(directory):
    """Fail closed when a regular file under *directory* has st_nlink != 1.

    Seatbelt denies creating a hard link inside an allowed directory, but a
    hard link planted there before sandbox-exec starts can still write the
    target. Symlinks are left in place: writes through them are denied.
    """
    root = os.path.normpath(os.path.abspath(_validate_path_text(directory)))
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        kept = []
        for dirname in dirnames:
            path = os.path.join(dirpath, dirname)
            try:
                st = os.lstat(path)
            except OSError as error:
                raise HubError('SANDBOX_UNAVAILABLE', f'Failed to lstat agy state path: {path}: {error}') from None
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                kept.append(dirname)
        dirnames[:] = kept
        for filename in filenames:
            path = os.path.join(dirpath, filename)
            try:
                st = os.lstat(path)
            except OSError as error:
                raise HubError('SANDBOX_UNAVAILABLE', f'Failed to lstat agy state path: {path}: {error}') from None
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            if st.st_nlink != 1:
                raise HubError(
                    'SANDBOX_UNAVAILABLE',
                    f'Agy state file has extra hard links (nlink={st.st_nlink}): {path}',
                )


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


def _append_rule(rules, seen, rule):
    if rule not in seen:
        seen.add(rule)
        rules.append(rule)


def _append_subpaths(rules, seen, paths):
    for variant in _unique_variants(paths):
        _append_rule(rules, seen, f'(subpath {_sbpl_quote(variant)})')


def _append_literals(rules, seen, paths):
    for variant in _unique_variants(paths):
        _append_rule(rules, seen, f'(literal {_sbpl_quote(variant)})')


def build_seatbelt_profile(
    *,
    workspace,
    tmpdir,
    workspace_writable=True,
    extra_write_subpaths=(),
    extra_write_rules=(),
    git_context=None,
    home_dir=None,
    deny_read_subpaths=None,
):
    """Generate a macOS Seatbelt SBPL profile string.

    Policy:
      - ``(allow default)`` (reads and network remain allowed by default).
      - ``(deny file-write* (subpath "/"))`` (all writes denied by default).
      - Selective ``(allow file-write* ...)`` for workspace (when writable),
        per-task tmpdir, necessary ``/dev/*`` devices, optional executor-specific
        allowlist entries, and minimal git worktree/object paths.
      - Explicit ``(deny file-write* ...)`` (placed AFTER broad allows, since
        SBPL evaluates last-matching-rule-wins) for ``<common>/config``,
        ``<common>/hooks``, ``<common>/info``, ``<common>/packed-refs``,
        ``<common>/refs/heads``, ``<common>/logs/refs/heads``, worktree pointer
        files, and worktree-local config files.
      - Final targeted ``(allow file-write* ...)`` ONLY for the task's own
        branch ref and reflog literals (and intermediate dir literals for mkdir
        when refs are packed).
      - Explicit ``(deny file-read* ...)`` for sensitive home directories
        (``~/.ssh``, ``~/.aws``, ``~/.gnupg`` by default), denying both the
        original path and any symlink realpath target (plus ``/private`` aliases).
    """
    ws_variants = _path_variants(workspace)
    tmp_variants = _path_variants(tmpdir)
    home_raw = _validate_path_text(home_dir if home_dir is not None else Path.home())
    home_variants = _path_variants(home_raw)

    lines = [
        '(version 1)',
        '(allow default)',
        '(deny file-write* (subpath "/"))',
    ]

    # 1. Broad allowed write locations.
    allow_rules = []
    seen_allow = set()
    if workspace_writable:
        _append_subpaths(allow_rules, seen_allow, ws_variants)
    _append_subpaths(allow_rules, seen_allow, tmp_variants)
    for dev_rule in DEFAULT_DEVICE_RULES:
        _append_rule(allow_rules, seen_allow, dev_rule)

    if extra_write_subpaths:
        _append_subpaths(allow_rules, seen_allow, extra_write_subpaths)
    for raw_rule in extra_write_rules:
        text = str(raw_rule).strip()
        if not text or '\x00' in text or '\n' in text or '\r' in text:
            raise HubError('INVALID_WORKSPACE', 'Seatbelt rule contains invalid control characters')
        _append_rule(allow_rules, seen_allow, text)

    gitdir = None
    commondir = None
    branch = None
    if git_context:
        gitdir = _canonical_path(git_context['gitdir']) if git_context.get('gitdir') else None
        commondir = _canonical_path(git_context['commondir']) if git_context.get('commondir') else None
        branch = git_context.get('branch') or None

    if workspace_writable and git_context:
        if gitdir and gitdir != commondir:
            _append_subpaths(allow_rules, seen_allow, [gitdir])
        if commondir:
            _append_subpaths(allow_rules, seen_allow, [os.path.join(commondir, 'objects')])

    lines.append('(allow file-write*')
    for rule in allow_rules:
        lines.append(f'  {rule}')
    lines.append(')')

    # 2. Explicit git metadata/config/hooks/info/ref denials (AFTER broad allows).
    deny_write_rules = []
    seen_deny_write = set()
    if commondir:
        _append_subpaths(deny_write_rules, seen_deny_write, [
            os.path.join(commondir, 'config'),
            os.path.join(commondir, 'hooks'),
            os.path.join(commondir, 'info'),
            os.path.join(commondir, 'refs', 'heads'),
            os.path.join(commondir, 'logs', 'refs', 'heads'),
        ])
        _append_literals(deny_write_rules, seen_deny_write, [
            os.path.join(commondir, 'config.lock'),
            os.path.join(commondir, 'packed-refs'),
            os.path.join(commondir, 'packed-refs.lock'),
        ])
    if gitdir and gitdir != commondir:
        _append_literals(deny_write_rules, seen_deny_write, [
            *(os.path.join(w, '.git') for w in ws_variants),
            os.path.join(gitdir, 'config.lock'),
            os.path.join(gitdir, 'config.worktree.lock'),
        ])
        _append_subpaths(deny_write_rules, seen_deny_write, [
            os.path.join(gitdir, 'config'),
            os.path.join(gitdir, 'config.worktree'),
            os.path.join(gitdir, 'commondir'),
            os.path.join(gitdir, 'gitdir'),
        ])

    if deny_write_rules:
        lines.append('(deny file-write*')
        for rule in deny_write_rules:
            lines.append(f'  {rule}')
        lines.append(')')

    # 3. Re-allow ONLY the task's own branch ref and reflog (AFTER refs/heads deny).
    if workspace_writable and commondir and branch:
        parts = _validate_branch_name(branch)
        branch_allow = []
        seen_branch = set()
        for common_variant in _path_variants(commondir):
            refs_heads = os.path.join(common_variant, 'refs', 'heads')
            logs_root = os.path.join(common_variant, 'logs')
            logs_refs = os.path.join(logs_root, 'refs')
            logs_heads = os.path.join(logs_refs, 'heads')
            ref_file = os.path.join(refs_heads, *parts)
            log_file = os.path.join(logs_heads, *parts)

            literals = [
                *_parent_dir_literals(refs_heads, parts),
                ref_file,
                ref_file + '.lock',
                logs_root,
                logs_refs,
                logs_heads,
                *_parent_dir_literals(logs_heads, parts),
                log_file,
                log_file + '.lock',
            ]
            for lit in literals:
                _append_rule(branch_allow, seen_branch, f'(literal {_sbpl_quote(lit)})')

        lines.append('(allow file-write*')
        for rule in branch_allow:
            lines.append(f'  {rule}')
        lines.append(')')

    # 4. Sensitive read denials (both original path and symlink realpath target, plus /private aliases).
    if deny_read_subpaths is None:
        raw_read_targets = [
            os.path.join(home_variant, rel)
            for rel in DEFAULT_DENY_READ_SUBPATHS
            for home_variant in home_variants
        ]
    else:
        raw_read_targets = list(deny_read_subpaths)

    read_targets = _unique_variants(raw_read_targets)
    if read_targets:
        lines.append('(deny file-read*')
        for target in read_targets:
            lines.append(f'  (subpath {_sbpl_quote(target)})')
        lines.append(')')

    return '\n'.join(lines) + '\n'


# Below the home directory. Never readable by acceptance commands, whatever a manifest allows.
SENSITIVE_HOME_PATHS = (
    '.ssh', '.aws', '.gnupg', '.azure', '.kube', '.docker', '.config', '.netrc', '.npmrc', '.pypirc',
    '.git-credentials', '.claude', '.claude.json', '.codex', '.gemini', '.agent-hub', '.zsh_history', '.bash_history',
    'Library/Keychains', 'Library/Application Support', 'Library/Cookies', 'Library/Messages', 'Library/Mail',
)


# Variables that move a CLI's credentials and transcripts, or Hub's own data, somewhere else.
SENSITIVE_PATH_VARIABLES = ('CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'GEMINI_CLI_HOME', 'AGENT_HUB_DATA_DIR', 'XDG_CONFIG_HOME',
                            'GNUPGHOME', 'AWS_SHARED_CREDENTIALS_FILE', 'KUBECONFIG', 'DOCKER_CONFIG')

# Toolchains and system files acceptance commands may read without being told so by a manifest.
ACCEPTANCE_READ_ROOTS = ('/System', '/usr', '/bin', '/sbin', '/opt', '/nix', '/Library', '/Applications', '/dev',
                         '/private/etc', '/private/var/db', '/private/var/select')


def _sensitive_paths():
    home = os.path.realpath(Path.home())
    moved = [path for name in SENSITIVE_PATH_VARIABLES for path in os.environ.get(name, '').split(os.pathsep)]
    return [os.path.join(home, name) for name in SENSITIVE_HOME_PATHS] + [p for p in moved if os.path.isabs(p)]


def sensitive_read_conflict(path):
    """The sensitive path that *path* is inside of or would expose, or None."""
    for target in _sensitive_paths():
        for candidate in _path_variants(path):
            for variant in _path_variants(target):
                if os.path.commonpath([candidate.lower(), variant.lower()]) in {candidate.lower(), variant.lower()}:
                    return target
    return None


def build_acceptance_profile(*, writable, readable=(), loopback=False):
    """Deny-by-default profile for running a repository's own commands without trusting them.

    Reads: ACCEPTANCE_READ_ROOTS plus *writable* and *readable*. /Users, volumes and other temp
    files stay hidden, and the sensitive paths are denied last so no allowance can reopen them.
    Writes: *writable* only.
    No network unless *loopback*, no other processes, no keychain, LaunchServices or Apple events.
    """
    allowed = _unique_variants([*writable, *readable])
    parents = {str(parent) for path in allowed for parent in Path(path).parents}

    def rules(kind, paths):
        return ' '.join(f'({kind} {_sbpl_quote(path)})' for path in paths)

    lines = [
        '(version 1)',
        '(deny default)',
        '(allow process-exec process-fork)',
        '(allow signal (target same-sandbox))',
        '(allow process-info* (target same-sandbox))',
        '(allow sysctl-read)',
        '(allow pseudo-tty)',
        '(allow ipc-posix-sem ipc-posix-shm*)',
        '(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo")'
        ' (global-name "com.apple.system.logger") (global-name "com.apple.system.notification_center"))',
        '(allow file-read* file-test-existence (literal "/") ' + rules('subpath', ACCEPTANCE_READ_ROOTS) + ')',
        '(deny file-read* ' + rules('subpath', ['/Library/Keychains', '/opt/homebrew/var', '/usr/local/var']) + ')',
        '(allow file-read-metadata (literal "/tmp") (literal "/var") (literal "/etc") (literal "/private"))',
        '(allow file-read-metadata ' + rules('literal', sorted(parents)) + ')',
        '(allow file-read* ' + rules('subpath', allowed) + ')',
        '(allow file-write* ' + rules('subpath', _unique_variants(writable)) + ' (literal "/dev/zero") '
        + ' '.join(DEFAULT_DEVICE_RULES) + ')',
        '(allow file-ioctl (literal "/dev/ptmx") (regex #"^/dev/tty.*"))',
    ]
    if loopback:
        # Outbound must be matched on the remote end only: an unbound socket's local end also matches
        # "localhost:*" and would open every address. Sockets such as docker or ssh-agent stay closed.
        sockets = rules('subpath', _unique_variants(writable))
        lines += [f'(allow network-outbound (remote ip "localhost:*") (remote unix-socket {sockets}))',
                  f'(allow network-bind network-inbound (local ip "localhost:*") (local unix-socket {sockets}))']
    lines.append('(deny file-read* file-write* ' + rules('subpath', _unique_variants(_sensitive_paths())) + ')')
    return '\n'.join(lines) + '\n'


def wrap_command(argv, profile, *, sandbox_exec=SANDBOX_EXEC):
    """Wrap *argv* with ``/usr/bin/sandbox-exec -p <profile> -- <argv...>``."""
    return [sandbox_exec, '-p', profile, '--', *argv]
