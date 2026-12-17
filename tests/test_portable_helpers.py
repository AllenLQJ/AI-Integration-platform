"""Optional diagnostics must not depend on the author's checkout layout."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load_script(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PortableHelperTests(unittest.TestCase):
    def test_preflight_preserves_proxy_and_uses_path_commands(self):
        with patch.dict(os.environ, {'HTTPS_PROXY': 'http://proxy.example:8080'}, clear=True):
            module = load_script('preflight_probe', ROOT / 'docs/probes/preflight.py')
        self.assertEqual(module.ENV['HTTPS_PROXY'], 'http://proxy.example:8080')
        calls = []

        def run(argv, cwd, timeout=150):
            calls.append(argv)
            return {'exit': 1, 'events': []}

        with tempfile.TemporaryDirectory() as temp, patch.object(module, 'OUT', Path(temp)), patch.object(module, 'run', run):
            with patch.dict(os.environ, {}, clear=True), patch('builtins.print'):
                module.main('codex')
                module.main('claude')
        self.assertEqual(calls[0][0], 'codex')
        self.assertEqual(calls[1][0], 'claude')


if __name__ == '__main__':
    unittest.main()
