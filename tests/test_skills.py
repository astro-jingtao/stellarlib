"""The skills tree shipped inside the package is complete (an installed
package whose skills directory came out empty would be a landing
defect)."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest

from stellarlib.skills import root

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestWheelContainsPackageData:
    def test_wheel_includes_every_declared_data_file(self, tmp_path):
        pytest.importorskip("setuptools")
        pytest.importorskip("wheel")
        # build from a clean copy: setuptools reuses a stale build/lib/
        # inside the checkout, which would let a dropped package-data
        # declaration pass unnoticed
        source = tmp_path / "src-copy"
        source.mkdir()
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            shutil.copy(REPO_ROOT / name, source / name)
        shutil.copytree(
            REPO_ROOT / "src",
            source / "src",
            ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"),
        )
        wheel_dir = tmp_path / "wheel"
        wheel_dir.mkdir()
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--no-build-isolation",
                "-w",
                str(wheel_dir),
                str(source),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            pytest.fail(f"wheel build failed:\n{result.stderr}")
        wheels = list(wheel_dir.glob("*.whl"))
        assert len(wheels) == 1, f"expected 1 wheel, got {wheels}\n{result.stdout}\n{result.stderr}"
        wheel = wheels[0]
        with zipfile.ZipFile(wheel) as zf:
            names = set(zf.namelist())
        for src_json in sorted((REPO_ROOT / "src" / "stellarlib").rglob("*.json")):
            assert src_json.relative_to(REPO_ROOT / "src").as_posix() in names, src_json
        for relative in (
            "stellarlib/skills/SKILL-DEPLOY.md",
            "stellarlib/skills/stellarlib/meta.yaml",
            "stellarlib/skills/stellarlib/skill/SKILL.md",
            "stellarlib/skills/stellarlib/skill/CHANGELOG.md",
            "stellarlib/skills/stellarlib/skill/references/families.md",
        ):
            assert relative in names, relative
        skill_text = (REPO_ROOT / "src/stellarlib/skills/stellarlib/skill/SKILL.md").read_text(
            encoding="utf-8"
        )
        assert "\nname: stellarlib\n" in skill_text


class TestSkillsTree:
    def test_skill_files_ship_as_package_data(self):
        root = files("stellarlib") / "skills"
        for relative in (
            "SKILL-DEPLOY.md",
            "stellarlib/skill/SKILL.md",
            "stellarlib/skill/references/families.md",
            "stellarlib/skill/CHANGELOG.md",
            "stellarlib/meta.yaml",
        ):
            assert (root / relative).is_file(), relative

    def test_discovery_entry_prints_the_root(self):

        assert root.name == "skills"
        assert (root / "SKILL-DEPLOY.md").is_file()

    def test_python_dash_m_entry_point(self):
        out = subprocess.run(
            [sys.executable, "-m", "stellarlib.skills"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "SKILL-DEPLOY.md" in out.stdout
