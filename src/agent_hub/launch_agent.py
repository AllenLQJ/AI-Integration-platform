"""Opt-in macOS supervision. Install from the Python environment that runs the Hub."""
import hashlib
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time

from .config import data_dir, private_dir
from .models import HubError


def location(root):
    # A separate job for each data directory. Never route a test client to the user's Hub.
    suffix = hashlib.sha256(os.fsencode(Path(root).resolve())).hexdigest()[:16]
    label = 'local.agent-hub.' + suffix
    return label, Path.home() / 'Library/LaunchAgents' / (label + '.plist')


def definition(root):
    label, _ = location(root)
    paths = [str(Path.home() / '.local/bin'), '/opt/homebrew/bin', '/usr/local/bin',
             '/usr/bin', '/bin', '/usr/sbin', '/sbin']
    return {
        'Label': label, 'RunAtLoad': True,
        # The existing drain and explicit /shutdown paths exit successfully.
        'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 5,
        'ProgramArguments': [sys.executable, '-I', '-m', 'agent_hub', 'daemon',
                             '--data-dir', str(Path(root).resolve())],
        'EnvironmentVariables': {'PATH': ':'.join(paths), 'LANG': 'en_US.UTF-8'},
        'WorkingDirectory': str(Path(root).resolve()), 'Umask': 0o077,
    }


def start_if_installed(root, timeout=8):
    if sys.platform != 'darwin':
        return False
    label, path = location(root)
    if not path.is_file():
        return False
    domain = f'gui/{os.getuid()}'
    job = domain + '/' + label
    deadline = time.monotonic() + timeout

    def remaining():
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise TimeoutError('launchctl startup timed out')
        return budget

    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # Never use kickstart -k: another client may have started a task in the meantime.
        if subprocess.run(['/bin/launchctl', 'kickstart', job], timeout=remaining(), **options).returncode:
            if subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(path)], timeout=remaining(), **options).returncode:
                # A simultaneous bootstrap can win the race.
                subprocess.run(['/bin/launchctl', 'kickstart', job], timeout=remaining(), check=True, **options)
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        raise TimeoutError('launchctl startup timed out') from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise HubError('DAEMON_UNAVAILABLE', f'无法启动 {label}，请检查本机 LaunchAgent') from exc
    return True


def install():
    if sys.platform != 'darwin':
        raise SystemExit('仅支持 macOS')
    from .client import Client
    root = data_dir()
    private_dir(root)
    label, path = location(root)
    if path.exists() or path.is_symlink():
        raise SystemExit(f'已有配置，未覆盖 {path}')
    client = Client(root)
    if client._connection_pid() is not None:
        raise SystemExit('请先用 agent-hub stop --drain 安全停止旧服务')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as output:
        os.fchmod(output.fileno(), 0o600)
        plistlib.dump(definition(root), output)
    client.ensure()
    print(label, 'pid', client.request('/health')['pid'])


if __name__ == '__main__':
    install()
