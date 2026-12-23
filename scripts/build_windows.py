"""从项目的 Python 3.11+ 虚拟环境构建独立的 Windows x64 stdio 服务。"""

import importlib.metadata
import importlib.util
import os
import shutil
import sys
import sysconfig
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build" / "windows"
OUTPUT = ROOT / "dist" / "bin"


def notices():
    """汇总已安装运行依赖和引导程序随包提供的许可声明。"""
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    blocks = [f"Python {sys.version.split()[0]}\n\n{python_license.read_text(encoding='utf-8')}"]
    packages = (
        "PyInstaller", "annotated-types", "anyio", "attrs", "bleak", "certifi", "click",
        "exceptiongroup", "h11", "httpcore", "httpx", "httpx-sse", "idna", "jsonschema",
        "jsonschema-specifications", "mcp", "pydantic", "pydantic-core", "pydantic-settings",
        "Pygments", "pyserial", "python-dotenv", "python-multipart", "pywin32", "referencing",
        "rpds-py", "sse-starlette", "starlette", "typing-extensions", "typing-inspection", "uvicorn",
    )
    projections = sorted(d.name for d in importlib.metadata.distributions() if d.name.lower().startswith("winrt-"))
    for name in (*packages, *projections):
        dist = importlib.metadata.distribution(name)
        texts = [
            f.read_text(encoding="utf-8")
            for f in dist.files or ()
            if ".dist-info" in f.parts[0] and f.name.lower().startswith(("license", "copying", "notice"))
        ]
        # pySerial 3.5 的 wheel 仅有 SPDX 标记和版权行，补全标准 BSD-3-Clause 条款。
        if name == "pyserial" and not texts:
            texts = [(ROOT / "scripts" / "pyserial-LICENSE.txt").read_text(encoding="utf-8")]
        if not texts:
            raise ValueError(f"{name} 未找到许可文件，请核对后再分发")
        blocks.append(f"{name} {dist.version}\n\n" + "\n".join(texts))
    (OUTPUT / "THIRD_PARTY_NOTICES.txt").write_text("\n\n--------\n\n".join(blocks), encoding="utf-8")


def main():
    if sys.platform != "win32" or sysconfig.get_platform() != "win-amd64":
        raise SystemExit("请使用 Windows x64 Python。")
    if sys.prefix == sys.base_prefix:
        raise SystemExit(r"请使用 .\.venv\Scripts\python.exe scripts\build_windows.py")

    BUILD.mkdir(parents=True, exist_ok=True)
    os.environ["PYINSTALLER_CONFIG_DIR"] = str(BUILD / "cache")
    with tempfile.TemporaryDirectory(dir=BUILD) as staging:
        if importlib.util.find_spec("PyInstaller") is None:
            # 只复用基础 Python 中的构建工具，防止不相关的全局模块进入发布包。
            tools = {"pyinstaller", "pyinstaller-hooks-contrib", "altgraph", "pefile"}
            base = Path(sys.base_prefix) / "Lib" / "site-packages"
            for dist in importlib.metadata.distributions(path=[str(base)]):
                if dist.name.lower() in tools:
                    for f in dist.files or []:
                        if ".." in f.parts or "__pycache__" in f.parts:
                            continue
                        target = Path(staging) / f
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(dist.locate_file(f), target)
            sys.path.append(staging)
        if importlib.util.find_spec("PyInstaller") is None:
            raise SystemExit("请先在构建环境安装 PyInstaller 6.14。")
        freeze()
        notices()


def freeze():
    from PyInstaller.__main__ import run

    options = [
        "--name", "icrobot-connect", "--onefile", "--console", "--noupx",
        "--distpath", str(OUTPUT), "--workpath", str(BUILD), "--specpath", str(BUILD),
        "--paths", str(ROOT / "src"), "--copy-metadata", "mcp",
        "--hidden-import", "anyio._backends._asyncio",
    ]
    # winrt-runtime 的内置 hook 负责动态类型和每个命名空间的 _table.pywinrt。
    for excluded in ("pytest", "_pytest", "fastmcp", "tkinter", "watchfiles", "websockets",
                     "setuptools", "pkg_resources", "rich", "email_validator", "yaml"):
        options.extend(["--exclude-module", excluded])
    run([*options, str(ROOT / "scripts" / "windows_entry.py")])


if __name__ == "__main__":
    main()
