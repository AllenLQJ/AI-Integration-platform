import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_MD = REPO_ROOT / "AGENTS.md"

_PATH_PREFIXES = ("src/", "scripts/", "docs/", "skills/", "tests/")
_PATH_EXTS = (".py", ".md", ".mjs", ".json")


def _extract_backtick_paths(text: str) -> list[str]:
    paths: list[str] = []
    for span in re.findall(r"`([^`\n]+)`", text):
        if any(ch in span for ch in (" ", "=", "*", "<", ">", "~")):
            continue
        if span.startswith(_PATH_PREFIXES) or span.endswith(_PATH_EXTS):
            paths.append(span)
    return paths


def _extract_command_scripts(text: str) -> list[str]:
    return re.findall(r"\bscripts/[A-Za-z0-9_./-]+\.py\b", text)


class AgentsMdTests(unittest.TestCase):
    def test_exists_and_line_limit(self) -> None:
        self.assertTrue(AGENTS_MD.is_file(), "根目录缺少 AGENTS.md")
        lines = AGENTS_MD.read_text(encoding="utf-8").splitlines()
        self.assertGreater(len(lines), 0, "AGENTS.md 不能为空")
        self.assertLessEqual(len(lines), 100, f"AGENTS.md 超过 100 行限制: {len(lines)}")

    def test_backtick_paths_exist(self) -> None:
        text = AGENTS_MD.read_text(encoding="utf-8")
        paths = _extract_backtick_paths(text)
        self.assertGreater(len(paths), 0, "AGENTS.md 中未检测到反引号路径引用")
        missing = [p for p in paths if not (REPO_ROOT / p).exists()]
        self.assertEqual(missing, [], f"AGENTS.md 引用的路径不存在: {missing}")

    def test_command_scripts_exist(self) -> None:
        text = AGENTS_MD.read_text(encoding="utf-8")
        scripts = _extract_command_scripts(text)
        self.assertGreater(len(scripts), 0, "AGENTS.md 中未检测到脚本命令")
        missing = [s for s in scripts if not (REPO_ROOT / s).is_file()]
        self.assertEqual(missing, [], f"AGENTS.md 命令中提到的脚本不存在: {missing}")


if __name__ == "__main__":
    unittest.main()
