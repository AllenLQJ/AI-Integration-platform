"""Tests for scripts/codemap.py using isolated temporary packages."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import codemap


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _build_sample_repo(root: Path) -> None:
    _write(root / "src" / "mypkg" / "__init__.py", 'PKG_VERSION = "1.0"\n')
    _write(
        root / "src" / "mypkg" / "core.py",
        (
            "from . import cycle_b\n"
            "\n"
            "DEFAULT_LIMIT: int = 10\n"
            "\n"
            "def helper_fn(x):\n"
            "    return x + 1\n"
            "\n"
            "class Engine:\n"
            "    def run(self, task):\n"
            "        return helper_fn(task)\n"
            "\n"
            "    async def stop(self):\n"
            "        return cycle_b.use_helper()\n"
        ),
    )
    _write(
        root / "src" / "mypkg" / "cycle_b.py",
        (
            "from .core import helper_fn\n"
            "\n"
            "def use_helper():\n"
            "    return helper_fn(1)\n"
        ),
    )
    _write(
        root / "src" / "mypkg" / "api.py",
        (
            "import mypkg.cycle_b as cb\n"
            "from .core import DEFAULT_LIMIT, Engine as CoreEngine\n"
            "\n"
            "def execute():\n"
            "    engine = CoreEngine()\n"
            "    cb.use_helper()\n"
            "    return engine.run(DEFAULT_LIMIT)\n"
        ),
    )
    _write(
        root / "scripts" / "run_tool.py",
        (
            "from mypkg.api import execute\n"
            "\n"
            "def main():\n"
            "    return execute()\n"
        ),
    )
    _write(
        root / "tests" / "test_core.py",
        (
            "from mypkg.core import Engine, helper_fn\n"
            "\n"
            "def test_engine():\n"
            "    assert Engine().run(1) == helper_fn(1)\n"
        ),
    )
    _write(
        root / "tests" / "test_api.py",
        (
            "from mypkg.api import execute\n"
            "\n"
            "def test_execute():\n"
            "    assert execute() == 11\n"
        ),
    )


def _run_cli(root: Path, *args: str) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        rc = codemap.main([args[0], "--root", str(root), *args[1:]])
    return rc, stdout.getvalue(), stderr.getvalue()


class CodemapTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _build_sample_repo(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_stdlib_only_no_agent_hub_import(self) -> None:
        source = (SCRIPTS_DIR / "codemap.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("agent_hub", imported)

    def test_defs_simple_method_and_qualified(self) -> None:
        rc, out, _ = _run_cli(self.root, "defs", "Engine.run", "--json")
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(len(payload["defs"]), 1)
        self.assertEqual(payload["defs"][0]["fullname"], "mypkg.core.Engine.run")
        self.assertEqual(payload["defs"][0]["kind"], "method")

        rc2, out2, _ = _run_cli(self.root, "defs", "mypkg.core.DEFAULT_LIMIT")
        self.assertEqual(rc2, 0)
        self.assertIn("src/mypkg/core.py:3  constant DEFAULT_LIMIT", out2)

        rc3, out3, _ = _run_cli(self.root, "defs", "stop", "--json")
        self.assertEqual(rc3, 0)
        self.assertEqual(json.loads(out3)["defs"][0]["kind"], "async_method")

    def test_refs_excludes_defs_and_tracks_aliases(self) -> None:
        rc, out, _ = _run_cli(self.root, "refs", "DEFAULT_LIMIT", "--json")
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertIn("limitations", payload)
        paths_kinds = {(r["path"], r["kind"]) for r in payload["refs"]}
        self.assertIn(("src/mypkg/api.py", "import"), paths_kinds)
        self.assertIn(("src/mypkg/api.py", "name"), paths_kinds)
        # Definition line in core.py (line 3) should not appear as a ref
        self.assertFalse(
            any(r["path"] == "src/mypkg/core.py" and r["line"] == 3 for r in payload["refs"])
        )

        # Alias import: `from .core import Engine as CoreEngine` -> CoreEngine() in api.py
        rc2, out2, _ = _run_cli(self.root, "refs", "Engine", "--json")
        self.assertEqual(rc2, 0)
        refs2 = json.loads(out2)["refs"]
        self.assertTrue(
            any(r["path"] == "src/mypkg/api.py" and r["context"] == "CoreEngine" for r in refs2)
        )

        # Text output includes path:line and limitation note
        rc3, text_out, _ = _run_cli(self.root, "refs", "helper_fn")
        self.assertEqual(rc3, 0)
        self.assertIn("src/mypkg/cycle_b.py:4  name: helper_fn", text_out)
        self.assertIn("getattr", text_out)

    def test_deps_direct_and_transitive_with_cycle(self) -> None:
        rc, out, _ = _run_cli(self.root, "deps", "mypkg.api", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["imports"], ["mypkg", "mypkg.core", "mypkg.cycle_b"])
        self.assertEqual(data["imported_by"], ["scripts.run_tool", "tests.test_api"])

        # Transitive closure must handle core <-> cycle_b cycle cleanly
        rc2, out2, _ = _run_cli(self.root, "deps", "mypkg.core", "--transitive", "--json")
        self.assertEqual(rc2, 0)
        data2 = json.loads(out2)
        self.assertIn("mypkg.cycle_b", data2["imports"])
        self.assertIn("mypkg.api", data2["imported_by"])
        self.assertIn("scripts.run_tool", data2["imported_by"])
        self.assertIn("tests.test_api", data2["imported_by"])
        self.assertIn("tests.test_core", data2["imported_by"])

        rc3, text_out, _ = _run_cli(self.root, "deps", "src/mypkg/api.py")
        self.assertEqual(rc3, 0)
        self.assertIn("src/mypkg/api.py:1  imports mypkg.cycle_b", text_out)

    def test_impact_and_git_diff(self) -> None:
        rc, out, _ = _run_cli(self.root, "impact", "src/mypkg/core.py", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["affected_tests"], ["tests/test_api.py", "tests/test_core.py"])
        self.assertEqual(data["test_patterns"], ["test_api.py", "test_core.py"])

        # Text output includes -p patterns
        rc2, text_out, _ = _run_cli(self.root, "impact", "src/mypkg/api.py")
        self.assertEqual(rc2, 0)
        self.assertIn("tests/test_api.py:1  test (-p test_api.py)", text_out)
        self.assertNotIn("test_core.py", text_out)

        # --git BASE using a temporary git repository
        subprocess.run(["git", "init"], cwd=self.root, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=self.root,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Tester"],
            cwd=self.root,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "add", "."], cwd=self.root, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "init"], cwd=self.root, check=True, capture_output=True
        )
        _write(
            self.root / "src" / "mypkg" / "api.py",
            (
                "import mypkg.cycle_b as cb\n"
                "from .core import DEFAULT_LIMIT, Engine as CoreEngine\n"
                "\n"
                "def execute():\n"
                "    return CoreEngine().run(DEFAULT_LIMIT) + cb.use_helper()\n"
            ),
        )
        rc3, out3, _ = _run_cli(self.root, "impact", "--git", "HEAD", "--json")
        self.assertEqual(rc3, 0)
        git_data = json.loads(out3)
        self.assertEqual(git_data["changed_modules"], ["mypkg.api"])
        self.assertEqual(git_data["affected_tests"], ["tests/test_api.py"])

    def test_outline(self) -> None:
        rc, out, _ = _run_cli(self.root, "outline", "src/mypkg/core.py", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        qualnames = [item["qualname"] for item in data["items"]]
        self.assertEqual(
            qualnames,
            ["DEFAULT_LIMIT", "helper_fn", "Engine", "Engine.run", "Engine.stop"],
        )

        rc2, text_out, _ = _run_cli(self.root, "outline", "src/mypkg/core.py")
        self.assertEqual(rc2, 0)
        self.assertIn("src/mypkg/core.py:8  class Engine", text_out)
        self.assertIn("src/mypkg/core.py:9    def run(self, task)", text_out)

    def test_impact_parent_package_init(self) -> None:
        _write(self.root / "src" / "mypkg" / "sub" / "__init__.py", "SUB = 1\n")
        _write(self.root / "src" / "mypkg" / "sub" / "worker.py", "def work():\n    return 1\n")
        _write(
            self.root / "tests" / "test_sub.py",
            "from mypkg.sub.worker import work\n\ndef test_work():\n    assert work() == 1\n",
        )
        rc, out, _ = _run_cli(self.root, "impact", "src/mypkg/__init__.py", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertIn("tests/test_api.py", data["affected_tests"])
        self.assertIn("tests/test_core.py", data["affected_tests"])
        self.assertIn("tests/test_sub.py", data["affected_tests"])

        rc2, out2, _ = _run_cli(self.root, "impact", "src/mypkg/sub/__init__.py", "--json")
        self.assertEqual(rc2, 0)
        data2 = json.loads(out2)
        self.assertEqual(data2["affected_tests"], ["tests/test_sub.py"])

    def test_impact_dynamic_loading_and_subprocess_fallback(self) -> None:
        _write(self.root / "scripts" / "sample_batch.py", "def run_batch():\n    return 42\n")
        _write(
            self.root / "tests" / "test_sample_batch.py",
            (
                "import importlib.util\n"
                "import subprocess\n"
                "from pathlib import Path\n\n"
                "SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'sample_batch.py'\n\n"
                "def test_dynamic():\n"
                "    spec = importlib.util.spec_from_file_location('sample_batch', SCRIPT)\n"
                "    assert spec is not None\n"
                "    _ = ['python', 'scripts/sample_batch.py']\n"
            ),
        )
        rc, out, _ = _run_cli(self.root, "impact", "scripts/sample_batch.py", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertIn("tests/test_sample_batch.py", data["affected_tests"])
        self.assertFalse(data["conservative_reasons"])
        self.assertIn("limitations", data)
        self.assertTrue(data["limitations"])

        rc2, text_out, _ = _run_cli(self.root, "impact", "scripts/sample_batch.py")
        self.assertEqual(rc2, 0)
        self.assertIn("# Note:", text_out)
        self.assertIn("test_sample_batch.py", text_out)

    def test_impact_package_init_selects_dynamic_string_import(self) -> None:
        _write(
            self.root / "tests" / "test_pkg_dist.py",
            (
                "import subprocess, sys\n\n"
                "SMOKE = '''\n"
                "import mypkg\n"
                "print(mypkg.PKG_VERSION)\n"
                "'''\n\n"
                "def test_dist():\n"
                "    assert 'mypkg' in SMOKE\n"
            ),
        )
        _write(
            self.root / "tests" / "test_pkg_importlib.py",
            (
                "import importlib\n\n"
                "def test_import_pkg():\n"
                "    mod = importlib.import_module('mypkg')\n"
                "    assert mod is not None\n"
            ),
        )
        rc, out, _ = _run_cli(self.root, "impact", "src/mypkg/__init__.py", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertIn("tests/test_pkg_dist.py", data["affected_tests"])
        self.assertIn("tests/test_pkg_importlib.py", data["affected_tests"])
        self.assertIn("tests/test_pkg_dist.py", data["fallback_matched_tests"])

    def test_impact_subprocess_dash_m_and_script_transitive_closure(self) -> None:
        _write(
            self.root / "src" / "mypkg" / "__main__.py",
            "from .api import execute\n\nif __name__ == '__main__':\n    execute()\n",
        )
        _write(
            self.root / "tests" / "test_cli_pkg_m.py",
            (
                "import subprocess, sys\n\n"
                "def test_cli_pkg():\n"
                "    cmd = [sys.executable, '-m', 'mypkg', 'status']\n"
                "    assert cmd[1] == '-m'\n"
            ),
        )
        _write(
            self.root / "tests" / "test_cli_submod_m.py",
            (
                "import subprocess, sys\n\n"
                "def test_cli_submod():\n"
                "    cmd = [sys.executable, '-m', 'mypkg.api']\n"
                "    assert cmd[2] == 'mypkg.api'\n"
            ),
        )
        _write(
            self.root / "tests" / "test_cli_script.py",
            (
                "import subprocess, sys\n\n"
                "def test_cli_script():\n"
                "    cmd = [sys.executable, 'scripts/run_tool.py']\n"
                "    assert cmd[1].endswith('.py')\n"
            ),
        )
        # core.py -> api.py -> __main__.py (and scripts/run_tool.py)
        rc, out, _ = _run_cli(self.root, "impact", "src/mypkg/core.py", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertIn("tests/test_cli_pkg_m.py", data["affected_tests"])
        self.assertIn("tests/test_cli_submod_m.py", data["affected_tests"])
        self.assertIn("tests/test_cli_script.py", data["affected_tests"])

    def test_impact_non_literal_importlib_and_exec_conservative(self) -> None:
        _write(self.root / "src" / "mypkg" / "isolated.py", "VALUE = 1\n")
        _write(
            self.root / "tests" / "test_dyn_importlib.py",
            (
                "import importlib\n\n"
                "def load(name):\n"
                "    return importlib.import_module(name)\n"
            ),
        )
        _write(
            self.root / "tests" / "test_dyn_exec.py",
            (
                "def run_code(src):\n"
                "    exec(src)\n"
            ),
        )
        rc, out, _ = _run_cli(self.root, "impact", "src/mypkg/isolated.py", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertFalse(data["recommend_full_suite"])
        self.assertIn("tests/test_dyn_importlib.py", data["affected_tests"])
        self.assertIn("tests/test_dyn_exec.py", data["affected_tests"])
        # Normal unrelated tests should not be forced in
        self.assertNotIn("tests/test_core.py", data["affected_tests"])
        self.assertNotIn("tests/test_api.py", data["affected_tests"])
        # Conservative reasons must be recorded in both conservative_reasons and limitations
        reasons_joined = "\n".join(data["conservative_reasons"])
        self.assertIn("test_dyn_importlib.py", reasons_joined)
        self.assertIn("test_dyn_exec.py", reasons_joined)
        self.assertIn("test_dyn_importlib.py", data["limitations"])
        self.assertIn("test_dyn_exec.py", data["limitations"])

    def test_impact_basename_only_downgraded_to_possible_tests(self) -> None:
        _write(self.root / "scripts" / "demo_job.py", "def run():\n    return 1\n")
        _write(
            self.root / "tests" / "test_demo_exact.py",
            "DOC = 'exercises scripts/demo_job.py'\n",
        )
        _write(
            self.root / "tests" / "test_demo_basename_only.py",
            "MOCK = 'tmp/demo_job.py'\n",
        )
        rc, out, _ = _run_cli(self.root, "impact", "scripts/demo_job.py", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["affected_tests"], ["tests/test_demo_exact.py"])
        self.assertEqual(data["possible_tests"], ["tests/test_demo_basename_only.py"])
        self.assertFalse(any("test_demo_basename_only.py" in c for c in data["suggested_commands"]))

        rc2, text_out, _ = _run_cli(self.root, "impact", "scripts/demo_job.py")
        self.assertEqual(rc2, 0)
        self.assertIn("possibly related tests", text_out)
        self.assertIn("tests/test_demo_basename_only.py", text_out)

    def test_impact_deleted_and_syntax_error_fallback(self) -> None:
        # Deleted / missing file
        rc, out, _ = _run_cli(self.root, "impact", "src/mypkg/deleted.py", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["recommend_full_suite"])
        self.assertIn("src/mypkg/deleted.py", data["unmatched_files"])
        self.assertTrue(data["fallback_reasons"])
        self.assertEqual(data["affected_tests"], ["tests/test_api.py", "tests/test_core.py"])
        self.assertEqual(len(data["suggested_commands"]), 1)
        self.assertIn("discover -s tests", data["suggested_commands"][0])
        self.assertIn(f"PYTHONPATH={shlex.quote(str((self.root / 'src').resolve()))}", data["suggested_commands"][0])
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", data["suggested_commands"][0])

        # Syntax error file
        _write(self.root / "src" / "mypkg" / "broken.py", "def bad(:\n    pass\n")
        rc2, out2, _ = _run_cli(self.root, "impact", "src/mypkg/broken.py", "--json")
        self.assertEqual(rc2, 0)
        data2 = json.loads(out2)
        self.assertTrue(data2["recommend_full_suite"])
        self.assertTrue(any(e["path"] == "src/mypkg/broken.py" for e in data2["parse_errors"]))

        rc3, text_out, _ = _run_cli(self.root, "impact", "src/mypkg/broken.py")
        self.assertEqual(rc3, 0)
        self.assertIn("WARNING:", text_out)
        self.assertIn("recommend full test suite", text_out)

    def test_impact_multi_pattern_commands_are_executable(self) -> None:
        _write(self.root / "src" / "mypkg" / "calc.py", "def add(a, b):\n    return a + b\n")
        _write(
            self.root / "src" / "mypkg" / "calc_api.py",
            "from .calc import add\n\ndef add_one(x):\n    return add(x, 1)\n",
        )
        _write(
            self.root / "tests" / "test_unit_calc.py",
            (
                "import unittest\n"
                "from mypkg.calc import add\n\n"
                "class CalcUnitTest(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(1, 2), 3)\n"
            ),
        )
        _write(
            self.root / "tests" / "test_unit_calc_api.py",
            (
                "import unittest\n"
                "from mypkg.calc_api import add_one\n\n"
                "class CalcApiUnitTest(unittest.TestCase):\n"
                "    def test_add_one(self):\n"
                "        self.assertEqual(add_one(1), 2)\n"
            ),
        )
        rc, out, _ = _run_cli(self.root, "impact", "src/mypkg/calc.py", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        cmds = data["suggested_commands"]
        self.assertEqual(len(cmds), 2)
        expected_src = str((self.root / "src").resolve())
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        for cmd in cmds:
            self.assertIn(f"PYTHONPATH={shlex.quote(expected_src)}", cmd)
            self.assertIn("PYTHONDONTWRITEBYTECODE=1", cmd)
            proc = subprocess.run(
                shlex.split(cmd),
                cwd=self.root,
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            self.assertIn("Ran 1 test", proc.stderr)

    def test_impact_git_rejects_malicious_base(self) -> None:
        subprocess.run(["git", "init"], cwd=self.root, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=self.root,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Tester"],
            cwd=self.root,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "add", "."], cwd=self.root, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "init"], cwd=self.root, check=True, capture_output=True
        )
        evil_out = self.root / "pwned.txt"
        rc, _out, err = _run_cli(self.root, "impact", f"--git=--output={evil_out}")
        self.assertNotEqual(rc, 0)
        self.assertIn("Invalid git base revision", err)
        self.assertFalse(evil_out.exists())

    def test_refs_qualified_includes_unknown_receiver_attr(self) -> None:
        _write(
            self.root / "src" / "mypkg" / "caller.py",
            (
                "from .core import Engine\n\n"
                "class Wrapper:\n"
                "    def __init__(self):\n"
                "        self.engine = Engine()\n\n"
                "    def go(self):\n"
                "        Engine.run(self.engine, 1)\n"
                "        return self.engine.run(2)\n"
            ),
        )
        rc, out, _ = _run_cli(self.root, "refs", "Engine.run", "--json")
        self.assertEqual(rc, 0)
        refs = json.loads(out)["refs"]
        contexts = {(r["path"], r["context"]) for r in refs}
        self.assertIn(("src/mypkg/caller.py", "Engine.run"), contexts)
        self.assertIn(("src/mypkg/caller.py", "self.engine.run"), contexts)


if __name__ == "__main__":
    unittest.main()
