# ICRobot 机器人编程 · WorkBuddy 上架说明

![ICRobot Connect 图标](connector/icon.svg)

**客户只需启用连接器，无需填写启动命令、安装路径或密钥。** 适用于 Windows x64、WorkBuddy 5.0.0 及以上版本。前提是发布者已经把对应版本的服务包发布到客户端可访问的 npm 仓库，并通过平台首装验证。

## 安装后如何启动

[WorkBuddy 连接器规范](https://open.workbuddy.cn/docs/connector) 中，stdio MCP 的 `runtime` 可以托管 Node.js，未提供托管 Python 的同等配置。连接器有安装目录，并不意味着该目录就是服务的工作目录，也不能由此推导出开发机的 Python 路径。

因此 [mcp.json](connector/mcp.json) 只声明一个本地服务：`npx --yes icrobot-connect@0.1.0`，由 WorkBuddy 准备 Node.js 20 或更高版本。首次获取运行时和服务包需要联网。[启动器](npm/launch.cjs) 从自身所在的 npm 包目录定位 `bin/icrobot-connect.exe`，沿用标准输入输出。可执行文件内含 Python 和运行依赖。用户不需要安装 Python、Node.js 或手动寻找程序。

```mermaid
flowchart TD
    A["发布者：发布固定版本的 npm 服务包"] --> B["验证安装后，提交连接器 ZIP"]
    B --> C["用户：在 WorkBuddy 中启用连接器"]
    C --> D["WorkBuddy 读取 mcp.json，准备 Node.js"]
    D --> E["npx 获取或复用指定版本的服务包"]
    E --> F["启动器按自身目录打开 Windows 本地服务"]
    F --> G["MCP 已就绪，等待用户指令"]
    G --> H{"请求自动连接时，已有可用连接？"}
    H -- 有 --> I["复用原连接"]
    H -- 无 --> J["先查 USB 串口"]
    J -- 有候选 --> K["单台连接，多台让用户选择"]
    J -- 枚举成功且无候选 --> L["扫描 BLE 蓝牙"]
    L -- 有候选 --> K
    L -- 无候选 --> M["询问用户希望使用的连接方式"]
```

### 客户第一次使用

1. 退出占用机器人的编程软件，停用旧的同名 MCP 和单独导入的 Skill。接好 USB 数据线并确认串口驱动可用，或开启电脑蓝牙和机器人的 BLE 广播。
2. 在 WorkBuddy 中启用「ICRobot 机器人编程」。先说“查看连接状态，先不要扫描或下载”，再说“自动连接机器人”。启用服务本身不会主动连接或写入机器人。
3. 只想看程序时请说“只生成代码，不下载”。直接描述功能时，随包 Skill 默认会生成代码、检查连接并下载。**新任务未指定坑位就写入 1 号，可能覆盖旧程序。** 可指定 1–5 号，下载确认不代表程序已启动。

连接器不要求账号密钥。串口和蓝牙通信在本机完成；设备标识、程序和工具结果会经过 WorkBuddy 会话。不要在程序或提示词中放入敏感凭证。

## 两个产物分别交给谁

| 构建产物 | 用途 |
| --- | --- |
| `dist/icrobot-connect-0.1.0.tgz` | 发布者上传到 npm。含启动器、Windows 服务和随包说明。不是 WorkBuddy 上架文件。 |
| `dist/icrobot-connect-0.1.0.zip` | 提交 WorkBuddy。含市场信息、启动配置、图标和完整 Skill。不是独立离线安装包。 |

ZIP 打开后第一层就是以下内容，不再套项目目录：

```text
├── connector-meta.json
├── mcp.json
├── icon.svg
└── skills/
    └── icrobot-connect/
        ├── SKILL.md
        ├── references/
        │   ├── api/
        │   └── errors.md
        └── scripts/
            └── display.py
```

发布配置的源文件在 [connector](connector/) 下，服务包装在 [npm](npm/) 下。打包时读取与 `mcp-server` 同级的 `skill/icrobot-connect`，不用维护第二份 Skill。不要把源码目录、虚拟环境、Inspector 的 `node_modules` 或整个 `dist` 提交给平台。

## 发布者构建与验证

在 Windows x64 上准备 Python 3.11、uv、Node.js 20+ 和 npm。在 `mcp-server` 目录执行以下 PowerShell 命令。PyInstaller 是构建工具，不是用户依赖。

```powershell
uv sync --locked
uv pip install --python .\.venv\Scripts\python.exe "pyinstaller>=6.14,<7"
.\.venv\Scripts\python.exe -X utf8 -m pytest -q
.\.venv\Scripts\python.exe -X utf8 scripts\build_windows.py
.\.venv\Scripts\python.exe -X utf8 scripts\build_connector.py
.\.venv\Scripts\python.exe -X utf8 scripts\test_package.py
```

构建脚本验证版本、单一服务、Skill 引用和 ZIP 文件清单，并在 `dist/icrobot-connect/` 展开一份供检查。只预览 ZIP 可给 `build_connector.py` 加 `--zip-only`。离线验证在独立临时目录安装本地 TGZ，使用正式启动参数追加 `--mock`，校验 MCP 握手、10 个工具及模拟串口和蓝牙下载。它不验证公共仓库、WorkBuddy 客户端或真实设备。

### 上架顺序

1. 核对 WorkBuddy 的 `source` 和 npm 包名归属，确认有权公开分发服务与依赖，检查第三方声明和 Windows 签名。若要对 EXE 签名，应在生成 TGZ 前完成。当前项目未声明开放源代码许可证。不要直接运行来源未经确认的同名 npm 包。
2. 由有发布权限的维护者核对 TGZ 内容，确认后将**测试过的 TGZ** 发布到 npm。下列命令只供发布者手动执行，第二条会公开上传，不属于本地构建流程。

   ```powershell
   npm.cmd publish .\dist\icrobot-connect-0.1.0.tgz --dry-run --access public
   npm.cmd publish .\dist\icrobot-connect-0.1.0.tgz --access public
   ```

3. 核实 npm 和 WorkBuddy 所用镜像已能获取自己发布的指定版本。用干净的 Windows x64 测试机在 WorkBuddy 中验证首次启动、重新打开、退出后释放端口，再按 [真机验收](../README.md#真机验收) 用获准覆盖的坑位测试。
4. 通过验收后，将 ZIP 提交 WorkBuddy 连接器审核。更新版本时同步修改 `pyproject.toml`、[connector-meta.json](connector/connector-meta.json)、[mcp.json](connector/mcp.json) 的固定版本和 [package.json](npm/package.json)，同步锁文件后重新构建。不要复用已发布的 npm 版本号。

### 常见问题

| 现象 | 处理 |
| --- | --- |
| 缺少 `connector-meta.json` | 上传生成的 ZIP，确认文件就在压缩包根目录。 |
| 启动报包不存在或版本不存在 | 发布者核实仓库、镜像同步和固定版本；客户检查网络及 WorkBuddy 版本，无需填 Python 路径。 |
| 服务已就绪但设备未连接 | 先请求“自动连接机器人”。端口被占用时关闭其他实例，蓝牙不可用时检查权限和设备广播。 |
| 下载超时 | 如果机器人仍在运行程序，先手动停止。写入结果未确认时先核对坑位，再按需重试。[下载恢复说明](../README.md#串口或蓝牙下载超时设备还连着怎么办) |
