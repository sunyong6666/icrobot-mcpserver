"""组装 WorkBuddy 上架 ZIP 和本地服务 npm 包。只在本地打包，不发布。"""

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import tomllib
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "workbuddy"
DIST = ROOT / "dist"
NAME = "icrobot-connect"
SKILL = ROOT.parent / "skill" / NAME


def check_manifests():
    connector = SOURCES / "connector"
    meta = json.loads((connector / "connector-meta.json").read_text("utf-8"))
    config = json.loads((connector / "mcp.json").read_text("utf-8"))
    package = json.loads((SOURCES / "npm" / "package.json").read_text("utf-8"))
    version = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or version != meta["version"] or version != package["version"]:
        raise ValueError("Python、npm、连接器的版本必须一致（主版本.次版本.修订号）")
    if meta["source"] != NAME or meta["type"] != "mcp" or package["name"] != NAME:
        raise ValueError("连接器标识、服务名和 npm 包名不一致")
    for key in ("name", "name_zh", "name_en", "description", "description_zh", "description_en"):
        if not isinstance(meta[key], str) or not meta[key].strip():
            raise ValueError(f"缺少 {key}")
    for key in ("examples_zh", "examples_en"):
        examples = meta[key]
        if not isinstance(examples, list) or not 2 <= len(examples) <= 5 or not all(
            isinstance(item, str) and item.strip() for item in examples
        ):
            raise ValueError(f"请提供 2–5 个有效的 {key} 示例")
    if set(config["mcpServers"]) != {NAME} or "auth_mode" in meta:
        raise ValueError("仅应包含一个无需认证的 ICRobot 本地服务")
    server = config["mcpServers"][NAME]
    if (server["type"] != "stdio" or server["command"] != "npx"
            or server["args"] != ["--yes", f"{NAME}@{version}"]
            or server["runtime"] != {"type": "node", "version": package["engines"]["node"]}
            or tuple(map(int, meta["minWorkbuddyVersion"].split("."))) < (5, 0, 0)):
        raise ValueError("请核对 mcp.json 的 npx 固定版本、Node 运行时及最低客户端版本")
    if ElementTree.parse(connector / "icon.svg").getroot().tag != "{http://www.w3.org/2000/svg}svg":
        raise ValueError("图标必须为 SVG")
    return version


def connector_files():
    files = {name: SOURCES / "connector" / name for name in ("connector-meta.json", "mcp.json", "icon.svg")}
    prefix = f"skills/{NAME}/"
    if not (SKILL / "SKILL.md").is_file():
        raise FileNotFoundError(f"缺少配套 Skill：{SKILL}")
    if not (SKILL / "SKILL.md").read_text("utf-8").startswith(f"---\nname: {NAME}\n"):
        raise ValueError("请检查 Skill 名称和 YAML 头部")
    for pattern in ("SKILL.md", "references/**/*.md", "scripts/display.py"):
        for source in sorted(SKILL.glob(pattern)):
            if not source.resolve().is_relative_to(SKILL.resolve()):
                raise ValueError(f"不能打包指向 Skill 外的链接：{source}")
            files[prefix + source.relative_to(SKILL).as_posix()] = source
    if prefix + "scripts/display.py" not in files:
        raise ValueError("缺少点阵转换工具")
    included = {p.resolve() for p in files.values()}
    for name, source in files.items():
        if name.endswith(".md"):
            for link in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", source.read_text("utf-8")):
                if "://" not in link and (source.parent / link).resolve() not in included:
                    raise ValueError(f"{name} 引用的文件未打包：{link}")
    return files


def build_zip(version):
    files = connector_files()
    target = DIST / NAME
    archive = DIST / f"{NAME}-{version}.zip"
    # 从白名单生成压缩包；不要把开发目录、旧版残留或父目录打进去。
    with TemporaryDirectory(dir=DIST) as temp:
        packed = Path(temp) / archive.name
        with ZipFile(packed, "w", compression=ZIP_DEFLATED) as out:
            for name, source in files.items():
                out.write(source, name)
        with ZipFile(packed) as check:
            if check.testzip() or set(check.namelist()) != set(files):
                raise ValueError("压缩包校验失败")
            check.extractall(target)
        packed.replace(archive)
    print(f"WorkBuddy: {archive} ({len(files)} files)")


def build_npm(version):
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm:
        raise SystemExit("构建 npm 包需要安装 Node.js 和 npm。")
    binary = DIST / "bin" / f"{NAME}.exe"
    if not binary.is_file():
        raise SystemExit("请先运行 scripts/build_windows.py 构建 Windows 服务。")
    with TemporaryDirectory(dir=DIST) as temp:
        stage = Path(temp)
        for filename in ("package.json", "launch.cjs", "README.md"):
            shutil.copyfile(SOURCES / "npm" / filename, stage / filename)
        (stage / "bin").mkdir()
        shutil.copyfile(binary, stage / "bin" / binary.name)
        notices = binary.parent / "THIRD_PARTY_NOTICES.txt"
        if not notices.is_file() or not notices.stat().st_size:
            raise SystemExit("缺少第三方许可声明，请重新运行 scripts/build_windows.py。")
        shutil.copyfile(notices, stage / notices.name)
        subprocess.run([npm, "pack", "--offline", "--ignore-scripts", "--cache", str(ROOT / "build" / "npm-cache"),
                        "--pack-destination", str(DIST)],
                       check=True, cwd=stage)
    print(f"npm: {DIST / f'{NAME}-{version}.tgz'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip-only", action="store_true", help="只生成连接器 ZIP，跳过服务打包")
    args = parser.parse_args()
    version = check_manifests()
    DIST.mkdir(exist_ok=True)
    build_zip(version)
    if not args.zip_only:
        build_npm(version)
