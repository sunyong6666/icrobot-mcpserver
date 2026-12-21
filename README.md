# ICRobot 本地蓝牙 MCP

支持 BLE 扫描、连接、下载程序、断开和状态查询。连接后自动发送切换下载模式指令。下载成功表示设备确认收到全部数据，不能据此判断程序已经运行。

## 扫描规则

`scan_devices` 只返回广播的 `service_uuids` 中包含 `0000fff0-0000-1000-8000-00805f9b34fb` 的设备。完整 UUID 匹配时忽略大小写，允许同时广播其他服务。无需手动传入 UUID。

可选参数 `name_contains` 在此基础上按名称进一步筛选。只有同时满足条件的设备才会进入本次连接候选列表。名称和服务 UUID 都不能证明设备身份。

## 安装（Windows / PowerShell）

要求 `uv` 和 Python 3.11+。浏览器测试还需要 Node.js 和 `npx`（当前项目配置兼容 Node.js 22.19.0）。真机测试需要可用的 BLE 适配器，以及已开启 BLE 广播的设备。只支持 SPP 的固件不会出现在 BLE 扫描中。MCP 服务在本机通过 stdio 运行，不对外部署。

```powershell
cd D:\aaa\icrobot-skill\mcp-server
uv sync
```

`uv` 会按 `uv.lock` 同步 `.venv`，不需要手动创建或激活它。移动项目后重新同步，并修改 WorkBuddy 配置里的绝对路径。

## 用 FastMCP 在浏览器测试

本机已安装 Inspector。在 `mcp-server` 目录运行：

```powershell
uv run fastmcp dev inspector .\server.py
```

换电脑或新检出项目时，先在该目录执行一次 `npm.cmd ci`，安装项目锁定的 Inspector 版本。`uv run` 会自动同步 Python 依赖。

打开终端给出的 Inspector 地址，在网页上点击 **Connect → Tools → List Tools**。运行 `scan_devices` 后，在同一会话里把设备的 `device_id` 填到 `connect_device`，再运行 `get_device_status` 或 `list_connections`。测试完用 `disconnect_device` 断开。

没有设备时，运行 `uv run fastmcp dev inspector .\server.py:mock_server`。扫描会返回两台模拟设备，结果标有 `mode=mock`。两种模式都可用 `Ctrl+C` 停止测试页。

## 下载程序

连接成功后，在同一会话选择 `download_program`，只需在 `program` 里填写完整代码。也可以指定 `slot`（1–5，默认 1）和 `timeout`（整次下载的秒数，默认 30）。**下载可能覆盖对应坑位的原程序。** 以下是工具调用参数示例：

```json
{"program": "print('你好')\n"}
```

只在 `ok=true` 且 `device_status=0` 时报告下载成功。返回的 `bytes_sent` 和 `packets_sent` 只统计设备已确认的数据字节和数据包，不计开始包和结束包。失败时看 `stage`（`start`、`data` 或 `end`）和 `error.code`。回执没有包序号，若返回 `reconnect_required=true`，请先断开并重新连接，再决定是否重新下载。服务不会自动重发。

### 设备协议

连接后先订阅 `0000fff2-0000-1000-8000-00805f9b34fb` 的通知，再向 `0000fff4-0000-1000-8000-00805f9b34fb` 写入两个字节 `CC 02`。该指令不附加 CRC、不等待 FFF2 回执。订阅或写入失败会尝试断开并返回错误。

程序按 UTF-8 编码，长度为 1–65535 字节。以下每个包都通过 FFF4 写入，必须等 FFF2 单字节通知 `00` 后才继续。

| 包 | 字节顺序 |
| --- | --- |
| 开始 | `BB 01` + 坑位（1 字节）+ 程序总字节数（2 字节）+ CRC16 |
| 数据 | `AA 02` + 最多 500 字节程序数据 + CRC16 |
| 结束 | `BB 02 81 F2`（含 CRC16） |

长度和 CRC 都是高字节在前。CRC 初值 `FFFF`，右移多项式 `A001`，覆盖每包除 CRC 本身外的全部字节。例：1 号坑位、600 字节程序的开始包为 `BB 01 01 02 58 BD 90`。

设备返回 `01` 表示下载失败（`DEVICE_DOWNLOAD_FAILED`），`02` 表示设备端超时（`DEVICE_DOWNLOAD_TIMEOUT`）。本机限制每包写入及等待回执合计最多 5 秒，并限制整次下载时间，任一超时返回 `DOWNLOAD_TIMEOUT`。回执格式异常、写入失败或断连也会立即停止发送。

## 接入 WorkBuddy

在 MCP 管理中添加本地 stdio 服务：

- 名称：`icrobot-bluetooth`
- 命令：`D:\aaa\icrobot-skill\mcp-server\.venv\Scripts\python.exe`
- 参数：`-m`、`icrobot_mcp.server`（两个独立参数）

需要 JSON 配置时参考同目录的 `workbuddy.mcp.json`，按平台配置界面填写/合并；不要覆盖已有 MCP 服务。已安装的 Python 包不依赖 WorkBuddy 当前工作目录。

配套 Skill 位于 `../skill/icrobot-bluetooth/SKILL.md`。按平台的 Skill 导入方式导入整个 `icrobot-bluetooth` 文件夹；Skill 只提供操作指引，MCP 服务仍需单独配置。本项目不会自动修改用户的 WorkBuddy 设置。

可依次在对话中说：

1. “扫描附近的 BLE 教学设备，列出名称和标识。”
2. “连接刚才列表里的第一个设备。”
3. “查看当前设备的连接状态。”
4. “把这段程序下载到 2 号坑位，允许覆盖原程序。”
5. “断开刚才连接的设备。”

MCP 服务显示在线，不等于硬件已连接。服务重启后需重新扫描、连接。不要同时启动多个 MCP 实例抢占同一个设备。

## 工具契约

六个工具的输入和输出结构统一定义在 [schemas.py](src/icrobot_mcp/schemas.py)，状态、阶段、模式及业务错误码统一定义在 [enums.py](src/icrobot_mcp/enums.py)。WorkBuddy 和 Inspector 可通过 `tools/list` 读取每个工具的 `inputSchema` 和 `outputSchema`。扫描返回 `ScannedDevice`，连接、断开、查询和连接列表共用 `DeviceSnapshot`。

连接失败阶段为 `connect` 或 `download_mode`，下载失败阶段为 `start`、`data` 或 `end`。下载尚未开始就被拒绝时没有 `device_status` 字段；已开始但未收到有效回执时该字段为 `null`。设备回执的有效值为 `0`（成功）、`1`（失败）、`2`（设备超时），不代表程序运行状态。

所有业务结果均返回 `ok` 和 `mode`（`real`/`mock`）。业务失败返回 `ok=false`、`error.code/message/retryable`；它仍是正常的 MCP 工具响应，调用方必须检查 `ok`。参数类型/schema 错误由 MCP SDK 处理。

| 工具 | 参数 | 返回重点 |
| --- | --- | --- |
| `scan_devices` | `timeout=5`，1–30 秒；可选 `name_contains` | `devices`、`count`；每项含 ID、名称、RSSI、广播 UUID 和连接状态 |
| `connect_device` | 扫描返回的 `device_id`；`timeout=15`，1–60 秒 | `device.connected`、`device.download_mode_sent`；失败时 `cleanup_complete` |
| `download_program` | `program`；可选 `slot=1`、`timeout=30`（1–300 秒） | `slot`、`bytes_sent`、`packets_sent`、`device_status` |
| `disconnect_device` | `device_id` | 是否确认断开；失败保留句柄供重试 |
| `get_device_status` | `device_id` | 单设备当前状态及断线原因 |
| `list_connections` | 无 | 本进程连接历史、`connected_count`、`max_connections=1` |

设备 ID 使用扫描返回的完整字符串，不能用列表序号或名称替代；不同系统的标识格式可能不同。最新扫描的匹配结果保留 120 秒，新的扫描会替换旧列表，扫描失败也会使旧列表失效。名称过滤只为检索，不是设备认证。空列表是正常扫描结果。

连接状态：`connecting` → `connected` / `disconnected`，清理或断开未确认时为 `disconnect_failed`。连接超时后尝试清理，最长再等待 5 秒。蓝牙操作串行执行，忙时新的下载直接返回 `BUSY`。状态查询可随时读取 `download_state`（`idle`、`downloading`、`succeeded`、`failed`）。`protocol_verified` 仅表示本次连接曾完整下载成功，不是设备身份认证。

第一版只允许一个活动连接，重复连接同一设备幂等，不会擅自切换设备。断线回调及状态查询会更新记录，无自动重连、动作重放或聊天主动推送。正常退出尝试断开；强制结束进程无法保证清理完成。

主要错误码：`INVALID_ARGUMENT`、`SCAN_REQUIRED`、`CONNECTION_LIMIT`、`PERMISSION_DENIED`、`BLUETOOTH_UNAVAILABLE`、`DEVICE_NOT_FOUND`、`SCAN_TIMEOUT`、`SCAN_FAILED`、`CONNECT_TIMEOUT`、`CONNECT_FAILED`、`DISCONNECT_REQUIRED`、`DISCONNECT_FAILED`、`UNKNOWN_DEVICE`、`SERVER_CLOSED`。未能确认的系统错误不会猜测成“设备被占用”等确定原因。

## 测试与模拟

```powershell
uv run pytest -q
```

测试覆盖扫描筛选、连接管理、CRC 和分包、逐包回执、超时、断线，以及 WorkBuddy 和 Inspector 两个入口的 stdio MCP 调用。测试使用模拟蓝牙设备，不连接真实硬件。

没有硬件时，可在 MCP 启动参数末尾加入 `--mock`。该模式返回两个 `SIMULATED-*` 设备，所有结果标明 `mode=mock`。它不会调用蓝牙，不能证明硬件可连接。正式连接时移除 `--mock`；真实蓝牙故障不会自动降级为模拟成功。

## 真机验收

开启电脑蓝牙和目标设备 BLE 广播，使用不带 `--mock` 的 MCP 配置。扫描并人工核对设备标识，连接选定设备，确认返回 `mode=real` 和 `connected=true`；关闭设备电源，再查询确认断线；重启设备、重新扫描并重连；最后调用断开并确认。不要仅凭同名广播认定设备身份。

若扫描成功但列表为空，先清空名称筛选条件，再确认固件在 BLE 广播或扫描响应中包含上述服务 UUID。仅在连接后的 GATT 服务表中提供该服务不会被扫描到。若扫描报错，检查蓝牙权限和适配器。若连接失败，检查设备是否被其他程序连接，并重新扫描。
