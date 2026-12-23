"""不用 npm、真实设备或相邻 Skill 仓库即可验证发布配置和目录层级。"""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from zipfile import ZipFile

import pytest


@pytest.fixture
def builder(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "build_connector.py"
    spec = spec_from_file_location("build_connector", script)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    module.DIST = tmp_path / "dist"
    module.DIST.mkdir()
    module.SKILL = tmp_path / "skill" / module.NAME
    (module.SKILL / "scripts").mkdir(parents=True)
    (module.SKILL / "scripts/display.py").touch()
    (module.SKILL / "SKILL.md").write_text(
        "---\nname: icrobot-connect\n---\n[display](scripts/display.py)\n", encoding="utf-8")
    return module


def test_workbuddy_archive(builder):
    version = builder.check_manifests()
    (builder.SKILL / ".git").mkdir()
    (builder.SKILL / ".git/config").touch()
    (builder.SKILL / "scripts/local.py").touch()
    builder.build_zip(version)
    with ZipFile(builder.DIST / f"icrobot-connect-{version}.zip") as archive:
        assert set(archive.namelist()) == {
            "connector-meta.json", "icon.svg", "mcp.json",
            "skills/icrobot-connect/SKILL.md", "skills/icrobot-connect/scripts/display.py",
        }


def test_reject_incomplete_skill(builder):
    with (builder.SKILL / "SKILL.md").open("a", encoding="utf-8") as doc:
        doc.write("[missing](references/missing.md)\n")
    with pytest.raises(ValueError, match="missing.md"):
        builder.connector_files()
