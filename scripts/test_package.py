"""在隔离目录离线安装本地 npm 包，按上架配置启动模拟版 MCP，不连接真机。"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client


DIST = Path(__file__).resolve().parents[1] / "dist"
NAME = "icrobot-connect"


async def check_service(params: StdioServerParameters):
    async with asyncio.timeout(60), stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            init = await session.initialize()
            assert init.serverInfo.name == NAME
            tools = await session.list_tools()
            assert len(tools.tools) == 9

            async def call(tool, **kwargs):
                reply = await session.call_tool(tool, kwargs)
                data = reply.structuredContent
                if reply.isError or not data or data.get("mode") != "mock" or not data.get("ok"):
                    raise RuntimeError(f"{tool} 未返回成功的模拟结果，停止测试：{reply.content}")
                return data

            # 即使启动器遗漏 --mock，也在任何扫描、连接和写入请求前退出。
            await call("list_connections")
            for transport in ("serial", "ble"):
                if transport == "serial":
                    connected = await call("connect_auto")
                else:
                    scan = await call("scan_devices", timeout=1)
                    connected = await call("connect_device", device_id=scan["devices"][0]["device_id"])
                device = connected["device"]
                assert device["transport"] == transport and device["state"] == "connected"
                result = await call("download_program", program="icrobot.display.clear()\n",
                                    expected_device_id=device["device_id"])
                assert result["device_status"] == 0 and result["slot"] == 1
                assert result["device_id"] == device["device_id"] and result["transport"] == transport
                await call("disconnect_device", device_id=device["device_id"])


def main():
    config = json.loads((DIST / NAME / "mcp.json").read_text(encoding="utf-8"))
    server = config["mcpServers"][NAME]
    args = server["args"]
    if (server["command"] != "npx" or len(args) != 2 or args[0] != "--yes"
            or not re.fullmatch(r"icrobot-connect@\d+\.\d+\.\d+", args[1])):
        raise SystemExit("请核对 mcp.json 中 npx 命令和固定版本。")
    archive = DIST / (args[1].replace("@", "-") + ".tgz")
    npm = shutil.which("npm.cmd")
    npx = shutil.which("npx.cmd")
    if not npm or not npx or not archive.is_file():
        raise SystemExit(f"需要 Windows npm.cmd、npx.cmd 和本地构建产物 {archive}。")

    with tempfile.TemporaryDirectory(prefix="机器人 MCP ") as folder:
        cwd = Path(folder)
        shutil.copyfile(archive, cwd / archive.name)
        # 标记隔离项目根目录，避免 npm 向上查找并解析用户目录中的其他项目。
        (cwd / "package.json").write_text('{"name":"icrobot-local-test","private":true}', encoding="utf-8")
        env = {
            **get_default_environment(),
            "COMSPEC": os.environ["COMSPEC"],
            "npm_config_cache": str(cwd / "cache"),
            "npm_config_userconfig": str(cwd / "user.npmrc"),
            "npm_config_globalconfig": str(cwd / "global.npmrc"),
            "npm_config_offline": "true",
            "npm_config_ignore_scripts": "true",
            "npm_config_update_notifier": "false",
        }
        subprocess.run([npm, "install", "--prefix", str(cwd), "--offline", "--ignore-scripts", "--no-audit", "--no-fund",
                        "--no-save", "--no-package-lock", "./" + archive.name],
                       cwd=cwd, env=env, check=True, timeout=45)
        params = StdioServerParameters(command=npx, args=[*args, "--mock"], cwd=cwd, env=env)
        asyncio.run(check_service(params))
    print("离线 npm 包验证通过：npx 启动、MCP 握手、9 个工具、模拟串口与蓝牙下载。")


if __name__ == "__main__":
    main()
