"""Property-based tests for workspace path normalization and admission checks."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

import hypothesis.configuration

hypothesis.configuration.set_hypothesis_home_dir(
    os.path.join(tempfile.gettempdir(), f'agent-hub-hypothesis-{os.getpid()}')
)

from hypothesis import given, settings
from hypothesis import strategies as st

from agent_hub.models import HubError
from agent_hub.workspaces import reject_cwd_in_hub_workspaces, workspace_key

_SAFE_SEGMENT = st.text(
    alphabet=st.characters(whitelist_categories=('Lu', 'Ll', 'Nd'), whitelist_characters='_- .'),
    min_size=1,
    max_size=12,
).filter(lambda s: s not in {'.', '..'} and not s.startswith(' ') and not s.endswith(' ') and '/' not in s and '\\' not in s)


def _private_alias(path: Path) -> str | None:
    """On macOS, /var and /tmp are symlinks to /private/var and /private/tmp."""
    if sys.platform != 'darwin':
        return None
    s = str(path)
    if s.startswith('/private/'):
        stripped = s[len('/private'):]
        if stripped.startswith(('/var/', '/tmp/')):
            return stripped
    elif s.startswith(('/var/', '/tmp/')):
        return '/private' + s
    return None


class PathPropertyTests(unittest.TestCase):
    @settings(max_examples=40, deadline=None, derandomize=True, database=None)
    @given(
        segments=st.lists(_SAFE_SEGMENT, min_size=1, max_size=4),
        trailing_slashes=st.integers(min_value=0, max_value=3),
        use_symlink=st.booleans(),
        use_dotdot=st.booleans(),
        use_private_alias=st.booleans(),
    )
    def test_equivalent_paths_produce_same_workspace_key(
        self, segments, trailing_slashes, use_symlink, use_dotdot, use_private_alias
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root.joinpath(*segments)
            target.mkdir(parents=True, exist_ok=True)
            sibling = root / 'detour'
            sibling.mkdir(exist_ok=True)

            canonical_key = workspace_key(target)

            variant = target
            if use_symlink:
                link = root / 'sym_link'
                link.symlink_to(target)
                variant = link
                if use_dotdot:
                    variant = root / 'detour' / '..' / 'sym_link' / '.'
            elif use_dotdot:
                variant = variant / '..' / variant.name / '.'

            variant_str = str(variant)
            if use_private_alias:
                alias = _private_alias(Path(os.path.abspath(variant_str)))
                if alias:
                    variant_str = alias
            if trailing_slashes:
                variant_str = variant_str + ('/' * trailing_slashes)

            self.assertEqual(workspace_key(variant_str), canonical_key)

    @settings(max_examples=40, deadline=None, derandomize=True, database=None)
    @given(
        hub_dir_name=st.sampled_from(['clones', 'worktrees']),
        sub_segments=st.lists(_SAFE_SEGMENT, min_size=0, max_size=3),
        trailing_slashes=st.integers(min_value=0, max_value=2),
        use_symlink=st.booleans(),
        use_dotdot=st.booleans(),
        use_private_alias=st.booleans(),
        flip_case=st.booleans(),
    )
    def test_hub_workspace_paths_always_rejected(
        self, hub_dir_name, sub_segments, trailing_slashes, use_symlink,
        use_dotdot, use_private_alias, flip_case
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / 'hub_data'
            hub_root = data_dir / hub_dir_name
            target = hub_root.joinpath(*sub_segments) if sub_segments else hub_root
            target.mkdir(parents=True, exist_ok=True)

            candidate = target
            if use_symlink:
                link = root / 'escape_link'
                link.symlink_to(target)
                candidate = link
                if use_dotdot:
                    candidate = root / 'detour' / '..' / 'escape_link' / '.'
            elif use_dotdot:
                candidate = candidate / '..' / candidate.name / '.'

            candidate_str = str(candidate)
            if use_private_alias:
                alias = _private_alias(Path(os.path.abspath(candidate_str)))
                if alias:
                    candidate_str = alias
            if flip_case and not use_symlink:
                # Replace hub_dir_name casing when filesystem is case-insensitive (macOS/Windows)
                # or test exact match on case-sensitive FS.
                upper_hub = data_dir / hub_dir_name.upper()
                if upper_hub.exists() and os.path.samefile(upper_hub, hub_root):
                    candidate_str = candidate_str.replace(f'/{hub_dir_name}', f'/{hub_dir_name.upper()}', 1)
            if trailing_slashes:
                candidate_str = candidate_str + ('/' * trailing_slashes)

            with self.assertRaises(HubError) as ctx:
                reject_cwd_in_hub_workspaces(candidate_str, data_dir)
            self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')

    @settings(max_examples=25, deadline=None, derandomize=True, database=None)
    @given(
        outside_name=st.sampled_from(['other', 'clones_backup', 'worktrees2', 'repo']),
        sub_segments=st.lists(_SAFE_SEGMENT, min_size=0, max_size=2),
    )
    def test_outside_hub_workspaces_allowed(self, outside_name, sub_segments):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / 'hub_data'
            (data_dir / 'clones').mkdir(parents=True, exist_ok=True)
            (data_dir / 'worktrees').mkdir(parents=True, exist_ok=True)

            outside = data_dir / outside_name
            target = outside.joinpath(*sub_segments) if sub_segments else outside
            target.mkdir(parents=True, exist_ok=True)

            # Should not raise
            reject_cwd_in_hub_workspaces(str(target), data_dir)
            reject_cwd_in_hub_workspaces(str(data_dir), data_dir)


if __name__ == '__main__':
    unittest.main()
