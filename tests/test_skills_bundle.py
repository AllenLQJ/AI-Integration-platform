import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def _load_script(name):
    path = ROOT / 'scripts' / f'{name}.py'
    spec = importlib.util.spec_from_file_location(f'test_{name}', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SkillBundleTests(unittest.TestCase):
    def test_repo_skill_mirrors_are_synced(self):
        sync_skills = _load_script('sync_skills')
        result = subprocess.run(
            [sys.executable, str(ROOT / 'scripts' / 'sync_skills.py'), '--check'],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        expected_files = sync_skills.discover_skill_files(ROOT)
        self.assertIn(f'{len(expected_files)} canonical file(s)', result.stdout)
        self.assertIn(Path('agent-hub-orchestrator/SKILL.md'), expected_files)
        self.assertIn(Path('plan-code-review-workflow/SKILL.md'), expected_files)

        for rel in expected_files:
            canonical = (ROOT / 'skills' / rel).read_text(encoding='utf-8')
            for mirror_root in ('.agents/skills', '.claude/skills', 'src/agent_hub/skills'):
                mirror = ROOT / mirror_root / rel
                self.assertTrue(mirror.is_file(), f'Missing mirror: {mirror}')
                self.assertEqual(mirror.read_text(encoding='utf-8'), canonical, f'Stale mirror: {mirror}')

    def test_sync_skills_check_sync_orphans_crlf_and_symlinks(self):
        sync_skills = _load_script('sync_skills')
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            tmp = base / 'repo'
            skill = tmp / 'skills' / 'demo-skill'
            (skill / 'templates').mkdir(parents=True)
            (skill / 'SKILL.md').write_text('# Demo Skill\n', encoding='utf-8')
            (skill / 'templates' / 'note.md').write_text('hello\n', encoding='utf-8')

            def run_sync(*argv):
                out = io.StringIO()
                err = io.StringIO()
                with patch.object(sync_skills, 'ROOT', tmp), patch.object(sys, 'argv', ['sync_skills.py', *argv]), \
                        redirect_stdout(out), patch('sys.stderr', err):
                    code = sync_skills.main()
                return code, out.getvalue(), err.getvalue()

            # Missing mirrors: --check exits 1 and writes nothing.
            code, out, _ = run_sync('--check')
            self.assertEqual(code, 1)
            self.assertIn('Missing or stale:', out)
            self.assertFalse((tmp / '.agents').exists())

            # Sync populates all 3 mirror roots.
            code, out, _ = run_sync()
            self.assertEqual(code, 0, out)
            code, _, _ = run_sync('--check')
            self.assertEqual(code, 0)

            # CRLF checkout on mirror is tolerated.
            mirror_file = tmp / '.agents' / 'skills' / 'demo-skill' / 'templates' / 'note.md'
            mirror_file.write_bytes(b'hello\r\n')
            code, _, _ = run_sync('--check')
            self.assertEqual(code, 0)

            # Unrelated user skills in .agents/.claude are never touched.
            user_skill = tmp / '.agents' / 'skills' / 'user-custom' / 'SKILL.md'
            user_skill.parent.mkdir(parents=True)
            user_skill.write_text('# User Custom\n', encoding='utf-8')
            code, _, _ = run_sync('--check')
            self.assertEqual(code, 0)

            # Replacing a stale hard-linked mirror file must not mutate the external link target.
            external_hardlink = base / 'external-hardlink.md'
            external_hardlink.write_text('stale-external', encoding='utf-8')
            mirror_file.unlink()
            os.link(external_hardlink, mirror_file)
            code, out, _ = run_sync()
            self.assertEqual(code, 0, out)
            self.assertEqual(external_hardlink.read_text(encoding='utf-8'), 'stale-external')
            self.assertEqual(mirror_file.read_text(encoding='utf-8'), 'hello\n')

            # Stale content, orphan file inside skill, and a renamed/removed canonical skill across all mirrors.
            mirror_file.write_bytes(b'stale\n')
            orphan = tmp / '.claude' / 'skills' / 'demo-skill' / 'templates' / 'old.md'
            orphan.write_text('orphan\n', encoding='utf-8')
            for root_name in ('.agents/skills', '.claude/skills', 'src/agent_hub/skills'):
                old_dir = tmp / root_name / 'removed-skill'
                old_dir.mkdir(parents=True)
                (old_dir / 'SKILL.md').write_text('# Old\n', encoding='utf-8')
            code, out, _ = run_sync('--check')
            self.assertEqual(code, 1)
            self.assertIn('Missing or stale:', out)
            self.assertIn('Extra or orphan:', out)
            self.assertIn('.agents/skills/removed-skill/SKILL.md', out)
            self.assertIn('.claude/skills/removed-skill/SKILL.md', out)

            code, out, _ = run_sync()
            self.assertEqual(code, 0, out)
            self.assertFalse(orphan.exists())
            for root_name in ('.agents/skills', '.claude/skills', 'src/agent_hub/skills'):
                self.assertFalse((tmp / root_name / 'removed-skill').exists())
            self.assertTrue(user_skill.is_file())
            self.assertEqual(mirror_file.read_text(encoding='utf-8'), 'hello\n')

            # Linked ancestor of mirror root (.agents -> outside) must be rejected before reading/writing/pruning.
            outside = base / 'outside'
            outside.mkdir()
            (outside / 'secret.txt').write_text('keep', encoding='utf-8')
            evil_dir = tmp / '.agents' / 'skills' / 'demo-skill' / 'linked'
            try:
                os.symlink(outside, evil_dir, target_is_directory=True)
                has_symlink = True
            except OSError:
                has_symlink = False
            if has_symlink:
                code, _, err = run_sync('--check')
                self.assertEqual(code, 2)
                self.assertIn('Skill sync failed:', err)
                evil_dir.unlink()

                import shutil
                shutil.rmtree(tmp / '.agents')
                os.symlink(outside, tmp / '.agents', target_is_directory=True)
                code, _, err = run_sync('--check')
                self.assertEqual(code, 2)
                self.assertIn('Skill sync failed:', err)
                code, _, err = run_sync()
                self.assertEqual(code, 2)
                self.assertFalse((outside / 'skills').exists())
                self.assertTrue((outside / 'secret.txt').is_file())
                (tmp / '.agents').unlink()

            # Missing skills/ directory exits 2.
            (skill / 'templates' / 'note.md').unlink()
            (skill / 'templates').rmdir()
            (skill / 'SKILL.md').unlink()
            skill.rmdir()
            (tmp / 'skills').rmdir()
            code, _, err = run_sync('--check')
            self.assertEqual(code, 2)
            self.assertIn('Skill sync failed:', err)

    def test_init_pcr_handoff_creates_rejects_hardlink_escape_and_replaces_atomically(self):
        init_pcr = _load_script('init_pcr_handoff')
        template_dir = ROOT / 'skills' / 'plan-code-review-workflow' / 'templates'
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            tmp = base / 'repo'
            tmp.mkdir()
            outside = base / 'outside.md'

            def run_init(*extra, spec_path='custom/SPEC.md', plan_path='custom/plan.md'):
                out = io.StringIO()
                err = io.StringIO()
                argv = [
                    'init_pcr_handoff.py',
                    '--feature', 'Multi-model router',
                    '--work-item', 'wi_123',
                    '--branch', 'hub/task_1',
                    '--spec-path', spec_path,
                    '--plan-path', plan_path,
                    *extra,
                ]
                with patch.object(init_pcr, 'ROOT', tmp), \
                        patch.object(init_pcr, 'TEMPLATE_DIR', template_dir), \
                        patch.object(sys, 'argv', argv), \
                        redirect_stdout(out), patch('sys.stderr', err):
                    code = init_pcr.main()
                return code, out.getvalue(), err.getvalue()

            # Reject path traversal, absolute paths, and identical spec/plan paths without writing.
            for bad_spec, bad_plan in (
                ('../outside.md', 'docs/plan.md'),
                (str(outside), 'docs/plan.md'),
                ('SPEC.md', './SPEC.md'),
            ):
                code, _, err = run_init(spec_path=bad_spec, plan_path=bad_plan)
                self.assertEqual(code, 2)
                self.assertIn('Invalid output path:', err)
                self.assertFalse(outside.exists())
                self.assertFalse((tmp / 'docs' / 'plan.md').exists())

            # Reject hard-linked spec and plan destinations even with --force.
            (tmp / 'a.md').write_text('x', encoding='utf-8')
            os.link(tmp / 'a.md', tmp / 'b.md')
            code, _, err = run_init('--force', spec_path='a.md', plan_path='b.md')
            self.assertEqual(code, 2)
            self.assertIn('same file', err)
            self.assertEqual((tmp / 'a.md').read_text(encoding='utf-8'), 'x')

            # --force replaces destination rather than mutating an external hard link in place.
            outside.write_text('external-keep', encoding='utf-8')
            linked_spec = tmp / 'linked-spec.md'
            os.link(outside, linked_spec)
            code, out, err = run_init('--force', spec_path='linked-spec.md', plan_path='linked-plan.md')
            self.assertEqual(code, 0, out + err)
            self.assertEqual(outside.read_text(encoding='utf-8'), 'external-keep')
            self.assertIn('# SPEC: Multi-model router', linked_spec.read_text(encoding='utf-8'))

            code, out, err = run_init()
            self.assertEqual(code, 0, out + err)
            spec_text = (tmp / 'custom' / 'SPEC.md').read_text(encoding='utf-8')
            plan_text = (tmp / 'custom' / 'plan.md').read_text(encoding='utf-8')
            self.assertIn('# SPEC: Multi-model router', spec_text)
            self.assertIn('`wi_123`', spec_text)
            self.assertIn('`wi_123`', plan_text)
            self.assertIn('`hub/task_1`', plan_text)
            self.assertNotIn('<Feature / Refactor Name>', spec_text)
            self.assertNotIn('YYYY-MM-DD', plan_text)

            # Second run without --force refuses overwrite.
            code, _, err = run_init()
            self.assertEqual(code, 1)
            self.assertIn('Refusing to overwrite', err)

            # With --force overwrites cleanly.
            code, out, err = run_init('--force')
            self.assertEqual(code, 0, out + err)


if __name__ == '__main__':
    unittest.main()
