"""Open or reuse the live Agent Hub dashboard in the current Orca worktree's browser pane.

Runs only inside an Orca session (ORCA_CLI_COMMAND is exported by Orca). The
MCP server calls it once per session on the first successful submit_task, and
`agent-hub dashboard --orca` calls it on demand. Liveness is read from the
page's data-hub-* attributes, never from UI text.
"""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

BOARD_RE = re.compile(r'http://127\.0\.0\.1:(\d{1,5})/dashboard/(live\.html|live)?(\?[^#]*)?(#.*)?')
WAIT_SECONDS = 12.0
DEFAULT_MACOS_ORCA_CLI = '/Applications/Orca.app/Contents/Resources/bin/orca'


class OrcaBoardError(Exception):
    pass


def default_controller(cwd=None):
    """Controller label: AGENT_HUB_CONTROLLER, else the working-directory name (e.g. Orca worktree mini-03)."""
    path = Path(cwd or Path.cwd())
    # Keep the worktree label when launching from a nested project directory.
    workspace = next((d for d in (path, *path.parents)
                      if d.parent.name == 'Orca' and d.parent.parent.name == 'workspaces'), path)
    raw = os.environ.get('AGENT_HUB_CONTROLLER') or workspace.name
    label = re.sub(r'[^A-Za-z0-9._-]', '-', raw).strip('-.')[:64]
    return label or None


def orca_cli():
    cli = os.environ.get('ORCA_CLI_COMMAND')
    return cli if cli and Path(cli).is_file() else None


def resolve_orca_cli(configured=None):
    """Locate the Orca CLI: configured path -> ORCA_CLI_COMMAND -> PATH -> macOS app bundle.

    When an explicit path is configured, do not fall back to other locations so
    misconfiguration or test isolation never invokes an unintended binary.
    """
    if configured is not None:
        if not isinstance(configured, str) or not configured.strip():
            return None
        path = Path(os.path.expanduser(configured))
        return str(path) if path.is_file() else None
    env_cli = orca_cli()
    if env_cli:
        return env_cli
    found = shutil.which('orca')
    if found and Path(found).is_file():
        return found
    if Path(DEFAULT_MACOS_ORCA_CLI).is_file():
        return DEFAULT_MACOS_ORCA_CLI
    return None


def _orca(cli, args, cwd, timeout=20):
    completed = subprocess.run([cli, *args, '--json'], cwd=cwd, capture_output=True, text=True, timeout=timeout)
    try:
        data = json.loads(completed.stdout or completed.stderr)
    except ValueError:
        raise OrcaBoardError('orca %s returned no JSON' % args[0]) from None
    if not data.get('ok', False):
        raise OrcaBoardError('orca %s failed: %s' % (args[0], (data.get('error') or {}).get('code', 'unknown')))
    return data.get('result') or {}


def _hub_state(cli, page, cwd):
    try:
        result = _orca(cli, ['eval', '--page', page, '--expression',
                             'JSON.stringify(Object.assign({}, document.documentElement.dataset))'], cwd, timeout=10)
        return json.loads(result.get('result') or '{}')
    except (OrcaBoardError, ValueError, subprocess.SubprocessError, OSError):
        return {}


def _wait_connected(cli, page, cwd, controller):
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        state = _hub_state(cli, page, cwd)
        if state.get('hubView') == 'live' and state.get('hubState') == 'connected' \
                and (state.get('hubController') or None) == controller:
            return state
        if state.get('hubState') == 'expired':
            break
        time.sleep(0.5)
    raise OrcaBoardError('dashboard did not report connected')


def _is_hub_page(cli, tab, port, cwd):
    """Only a page that proves it is an Agent Hub dashboard may be navigated: it exposes
    data-hub-view, or it is an older Hub page on this Hub's port titled "Agent Hub".
    Anything else (another local service on 127.0.0.1) is never touched."""
    match = BOARD_RE.fullmatch(tab.get('url') or '')
    if not match:
        return False
    if _hub_state(cli, tab['browserPageId'], cwd).get('hubView') in {'live', 'history'}:
        return True
    return int(match.group(1)) == port and str(tab.get('title') or '').startswith('Agent Hub')


def _pick(tabs, port, controller):
    """Candidate tabs to reuse, best first: same-controller live page, other live page, older dashboard page."""
    ranked = []
    for tab in tabs:
        match = BOARD_RE.fullmatch(tab.get('url') or '')
        if not match or not tab.get('browserPageId'):
            continue
        live = bool(match.group(2))
        label = (parse_qs((match.group(3) or '?')[1:]).get('controller') or [None])[0]
        rank = 0 if live and label == controller and int(match.group(1)) == port else 1 if live else 2
        ranked.append((rank, tab))
    return [tab for _, tab in sorted(ranked, key=lambda item: item[0])], ranked


def ensure_board(client, cwd=None, controller=None, cli=None, create=True):
    """Make the worktree's browser pane show this controller's live dashboard. Returns a status dict."""
    cli = cli or orca_cli()
    if not cli:
        return {'status': 'skipped', 'reason': 'not running inside Orca'}
    cwd = str(Path(cwd or Path.cwd()).resolve())
    client.ensure()
    port = urlsplit(json.loads((client.root / 'connection.json').read_text(encoding='utf-8'))['url']).port
    tabs = _orca(cli, ['tab', 'list'], cwd).get('tabs') or []
    page = tab = None
    for candidate in _pick(tabs, port, controller)[0]:
        if _is_hub_page(cli, candidate, port, cwd):
            page, tab = candidate['browserPageId'], candidate
            break
    if page:
        state = _hub_state(cli, page, cwd)
        if state.get('hubView') == 'live' and state.get('hubState') == 'connected' \
                and (state.get('hubController') or None) == controller and str(port) in (tab.get('url') or ''):
            return {'status': 'reused', 'page': page}
    if not page and not create:
        return {'status': 'absent'}
    body = {'view': 'live', **({'controller': controller} if controller else {})}
    url = client.request('/dashboard/ticket', body)['url']
    parsed = urlsplit(url)
    if parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or parsed.path != '/dashboard/live.html' \
            or not parsed.fragment.startswith('ticket='):
        raise OrcaBoardError('unexpected dashboard URL')
    if page:
        # Re-check right before navigating: the user may have moved this tab elsewhere meanwhile.
        current = next((t for t in _orca(cli, ['tab', 'list'], cwd).get('tabs') or []
                        if t.get('browserPageId') == page), None)
        if not current or current.get('url') != tab.get('url') or not _is_hub_page(cli, current, port, cwd):
            page = None
    if page:
        # Same URL plus a new #ticket is only a fragment change and would not reload the
        # page (old code, ticket never consumed): leave the page first.
        _orca(cli, ['goto', '--page', page, '--url', 'about:blank'], cwd)
        _orca(cli, ['goto', '--page', page, '--url', url], cwd)
        status = 'refreshed'
    else:
        page = _orca(cli, ['tab', 'create', '--url', url, '--split', 'right'], cwd).get('browserPageId')
        if not page:
            raise OrcaBoardError('orca tab create returned no page')
        status = 'opened'
    _wait_connected(cli, page, cwd, controller)
    return {'status': status, 'page': page}
