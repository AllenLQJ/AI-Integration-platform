"""Property-based tests for executor permission_policy invariants."""
import json
import os
import tempfile
import unittest
from pathlib import Path

import hypothesis.configuration

hypothesis.configuration.set_hypothesis_home_dir(
    os.path.join(tempfile.gettempdir(), f'agent-hub-hypothesis-{os.getpid()}')
)

from hypothesis import given, settings
from hypothesis import strategies as st

from agent_hub.config import adapters
from agent_hub.models import HubError

_MODES = ('read_only', 'edit_worktree', 'delegate', 'text_only')
_OS_SANDBOX_ENFORCERS = frozenset({
    'codex_sandbox',
    'antigravity_seatbelt_and_disposable_worktree',
    'antigravity_seatbelt_and_worktree',
})
_NON_SANDBOX_ENFORCERS = frozenset({
    'none',
    'claude_code_tools',
    'antigravity_delegate',
    'antigravity_disposable_worktree_without_os_sandbox',
    'antigravity_worktree_without_os_sandbox',
    'muse_and_client_permissions',
    'remote_hub_and_executor',
    'executor',
})


def _build_test_agents_config(
    codex_sandbox_mode: str,
    codex_readonly_sandbox: str,
    codex_network_access: bool,
    codex_web_search: str,
    agy_os_sandbox: str,
    remote_mode: str,
) -> dict:
    return {
        'agents': {
            'codex': {
                'executable': 'codex',
                'sandbox_mode': codex_sandbox_mode,
                'readonly_sandbox': codex_readonly_sandbox,
                'network_access': codex_network_access,
                'web_search': codex_web_search,
            },
            'claude': {'executable': 'claude'},
            'antigravity': {
                'executable': 'agy',
                'os_sandbox': agy_os_sandbox,
            },
            'muse': {
                'bridge_url': 'http://127.0.0.1:9999',
                'token': 'dummy-token',
            },
            'remote-node': {
                'kind': 'remote',
                'ssh_host': 'example-host',
                'python': '/usr/bin/python3',
                'data_dir': '/tmp/remote-hub',
                'agent': 'codex',
                'cwd': '/tmp/remote-repo',
                'mode': remote_mode,
                'platform': 'linux',
            },
            'cmd-tool': {
                'kind': 'command',
                'executable': '/usr/bin/true',
                'args': ['{prompt}'],
                'modes': ['delegate', 'edit_worktree'],
            },
        }
    }


_CODEX_MODES = st.sampled_from([
    ('workspace-write', 'enabled'),
    ('danger-full-access', 'enabled'),
    ('danger-full-access', 'disabled'),
])


class PermissionPolicyPropertyTests(unittest.TestCase):
    @settings(max_examples=48, deadline=None, derandomize=True, database=None)
    @given(
        codex_cfg=_CODEX_MODES,
        codex_network_access=st.booleans(),
        codex_web_search=st.sampled_from(['default', 'disabled']),
        agy_os_sandbox=st.sampled_from(['seatbelt', 'off']),
        remote_mode=st.sampled_from(['read_only', 'edit_worktree', 'delegate']),
        mode=st.sampled_from(_MODES),
    )
    def test_permission_policy_invariants_across_adapters_and_modes(
        self, codex_cfg, codex_network_access, codex_web_search, agy_os_sandbox, remote_mode, mode
    ):
        codex_sandbox_mode, codex_readonly_sandbox = codex_cfg
        cfg = _build_test_agents_config(
            codex_sandbox_mode,
            codex_readonly_sandbox,
            codex_network_access,
            codex_web_search,
            agy_os_sandbox,
            remote_mode,
        )
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
            loaded = adapters(tmp)

        for name, adapter in loaded.items():
            if mode not in adapter.capabilities:
                # ValidatedExecutor (command) rejects unsupported modes with UNSUPPORTED_MODE.
                if name == 'cmd-tool':
                    with self.assertRaises(HubError) as ctx:
                        adapter.permission_policy(mode)
                    self.assertEqual(ctx.exception.code, 'UNSUPPORTED_MODE')
                continue

            policy = adapter.permission_policy(mode)
            self.assertIsInstance(policy, dict)
            enforced_by = policy.get('enforced_by')
            enforced = policy.get('enforced')
            os_sandbox = policy.get('os_sandbox')

            self.assertIsInstance(enforced_by, str)
            self.assertTrue(enforced_by)
            self.assertIs(type(enforced), bool)
            self.assertIs(type(os_sandbox), bool)

            # Invariant 1: enforced_by == 'none' implies enforced is False.
            if enforced_by == 'none':
                self.assertFalse(enforced)
                self.assertFalse(os_sandbox)

            # Invariant 2: os_sandbox is consistent with enforced_by.
            if os_sandbox:
                self.assertIn(enforced_by, _OS_SANDBOX_ENFORCERS)
                self.assertTrue(enforced)
            else:
                self.assertIn(enforced_by, _NON_SANDBOX_ENFORCERS)

            # Invariant 3: read_only either blocks write or marks enforced=False with explanatory scope_note.
            if mode == 'read_only':
                allows_write = policy.get('allows_write')
                if allows_write is not False:
                    self.assertFalse(enforced)
                    note = policy.get('scope_note', '')
                    self.assertIsInstance(note, str)
                    self.assertTrue(note.strip())

            # Invariant 4: network_isolated is False (or absent) unless OS sandbox is enforced and network is isolated.
            net_iso = policy.get('network_isolated')
            if net_iso is True:
                self.assertTrue(os_sandbox)
                self.assertTrue(enforced)
                self.assertEqual(name, 'codex')
                self.assertEqual(codex_web_search, 'disabled')
                if mode == 'edit_worktree':
                    self.assertFalse(codex_network_access)
            elif name in {'claude', 'antigravity', 'muse', 'remote-node'}:
                self.assertIs(net_iso, False)


if __name__ == '__main__':
    unittest.main()
