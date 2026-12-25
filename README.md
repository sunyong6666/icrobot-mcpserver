# icrobot-connect：ICRobot USB 串口与 BLE 蓝牙 MCP 服务

MCP 服务名为 `icrobot-connect`，本地配套 Skill 名为 `icrobot-skill`。同一个 stdio 服务管理 USB 串口与 BLE 蓝牙，同时只允许一台设备在线。两种连接分别实现扫描、连接及下载协议，共用连接记录、状态查询、断开和程序下载入口。

**WorkBuddy 市场版（Windows x64）**：发布后，用户在 WorkBuddy 5.0.0 或更新版本中启用「ICRobot 机器人编程」即可，无需填写启动路径。开发者请看 [发布说明、启动流程图与打包命令](workbuddy/README.md)。只上传连接器 ZIP 不会发布服务程序。

## 怎么选择连接

未指定目标或连接方式时，调用 `connect_auto({})`。它只连接，不下载：

1. 有可用连接就复用，不因插入 USB 线切换原设备。
2. 没有连接时先枚举 USB 串口，只保留 VID 为 `1A86` 的端口。仅当枚举成功且没有候选时，才扫描 BLE 广播中包含 `0000fff0-0000-1000-8000-00805f9b34fb` 的设备。
3. 唯一候选自动连接；多台时返回 `MULTIPLE_DEVICES` 和 `candidates`，请用户选择，不猜测。两边都没有候选才返回 `NO_DEVICES`，由 Skill 询问“你想用 USB 串口还是蓝牙连接？”。

扫描报错、端口被占用、连接失败或模式切换失败，都不等于没扫到设备。此时停止并反馈，不自动换通道。指定了方式或设备时，请按下面的手动路径连接。VID、端口名、广播名称和 UUID 只用于筛选，不能证明设备身份。

## 本地源码开发（Windows / PowerShell）

要求 `uv` 和 Python 3.11+。浏览器测试还需要 Node.js 和 `npx`。串口真机需要 USB 数据线和可用的串口驱动；蓝牙真机需要 BLE 适配器和设备广播，不支持经典蓝牙 SPP。

在包含 `pyproject.toml` 的 `mcp-server` 目录执行：

```powershell
uv sync
```

`uv` 会按 `uv.lock` 同步开发环境 `.venv`（包括串口依赖 `pyserial`）。移动源码后需要重新同步并更新本地调试配置。市场版不依赖这个目录。

## 用 FastMCP 在浏览器测试

本机已安装 Inspector。在 `mcp-server` 目录运行：

```powershell
uv run fastmcp dev inspector .\server.py
```

换电脑或新检出项目时，先在该目录执行一次 `npm.cmd ci`，安装项目锁定的 Inspector 版本。`uv run` 会自动同步 Python 依赖。

打开终端给出的 Inspector 地址，点击 **Connect → Tools → List Tools**。同一会话中任选一条路径：

- 自动：调用 `connect_auto`，参数为 `{}`。
- 指定串口：先调用 `list_serial_ports`，将返回的 `port` 传给 `connect_serial`，如 `{"port":"COM5"}`。
- 指定蓝牙：先调用 `scan_devices`，将返回的完整 `device_id` 传给 `connect_device`。

再用 `list_connections` 查看 `active_transport` 和 `active_device_id`。例如串口可能为 `serial` 和 `serial:COM5`；查询和断开传完整 ID：`{"device_id":"serial:COM5"}`。测试完用 `disconnect_device` 断开。

没有硬件时，运行 `uv run fastmcp dev inspector .\server.py:mock_server`。模拟环境有一个串口 COM5 和两台 BLE 设备，结果标有 `mode=mock`。用 `Ctrl+C` 停止测试页。

## 下载程序

确认只有一个在线目标，快照中 `state=connected`、`connected=true`、`download_ready=true` 且 `download_state` 为 `idle` 或 `succeeded`。同一会话调用 `download_program`，传入完整程序（1–65535 个 UTF-8 字节），由服务选择当前连接对应的协议。**可能覆盖原程序。** 建议把核对过的 ID 填入可选参数 `expected_device_id`，防止核对后连接发生变化；不符时返回 `TARGET_MISMATCH`，不写入。

```json
{"program":"print('你好')\n","slot":1,"expected_device_id":"serial:COM5"}
```

核对返回的目标、通道与坑位，只有 `ok=true` 且 `device_status=0` 才表示设备确认下载成功，不能据此判断程序已运行。`bytes_sent` 和 `packets_sent` 只统计已确认的程序字节和数据包。下载超时不等于断线，也不能据此断定程序没有写入。服务不会自动重发。

### 串口或蓝牙下载超时，设备还连着怎么办？

先用 `list_connections({})` 查当前实例及原设备，或用 `get_device_status` 查询原 ID。不要用扫描结果判断连接状态。**机器人运行程序时，串口和蓝牙都可能无法下载。** 若正在运行，请先手动停止。MCP 无法判断程序是否在运行，也不会发送停止指令。

| 观察结果 | 该怎么做 |
| --- | --- |
| `state=connected`、`download_state=failed`、`download_ready=false` | 串口仍打开或蓝牙仍连接，但上次下载失败。检查 `last_download_error` 和 `last_download_stage`。不要因下载失败就重扫。 |
| 串口连接返回 `stage=download_mode` 和 `CONNECT_TIMEOUT` | 未收到模式确认或持续有效上报，尚未上传脚本。若提示「等待1上电」，先确认主机已开机并完成启动。超时不代表设备正在运行程序。检查 `cleanup_complete`；端口已释放时，用户要求重试再连接原串口，不调用恢复工具。 |
| `state=verifying` | 正在核实连接，仍保留客户端。稍后复查原 ID，不写入、不切换、不把它说成已断开。 |
| `state=disconnected` | 本实例已判定断开，查看 `disconnect_reason`。用户要求重连时只连接原目标。 |
| 没有原设备记录或返回 `UNKNOWN_DEVICE` | 比较先前与当前的 `instance_id`。实例不同可能是服务重启或切换了进程；当前实例没有记录不代表物理断线。先检查原实例是否还占用设备。 |

**串口再次下载**：同一实例的原串口仍连接、上次下载失败时，用户再次要求下载才用原 `expected_device_id` 调用一次 `download_program`。即使 `download_ready=false`，以下两种状态也可按原目标发起新请求。两者都只上传本次指定的程序，失败不会自动重发。

- `serial_retry_ready=true`：在原连接重新准备下载。若旧命令没有回应，先等待迟到回执，重新握手后再短暂检查多余状态。
- `serial_reopen_ready=true`：上次回执残缺、冲突或写入不完整。新请求须指定原设备，服务先关闭旧句柄，核对原端口、VID、PID 和可用序列号，在同一把锁下重开一次。关闭未确认、设备信息变化或下载通道未就绪就停止，不切换蓝牙。没有序列号时无法区分同一端口上的同型号替换设备；更换设备后请重新选机。

只查状态不会恢复或重开端口。协议没有请求序号，不能排除任意迟到的同形回执。没有收到明确上传确认时，写入结果未知。

**蓝牙下载超时且仍在线**：先问“机器人还在运行程序吗？如果在运行，请先手动停止再重试。”等待本次超时后的答复，不自动恢复、不直接询问重连。开始阶段尚未发送程序正文；传输或结束阶段没有确认时，请先核对坑位。只有用户确认已停止或未运行并要求重试或恢复时，才在恢复调用中传 `program_stopped_confirmed=true`。否则返回 `STOP_CONFIRMATION_REQUIRED`，即使传入重连许可也不会操作设备。

**仅恢复通道，或 BLE 失败后重新下载**：原设备在当前实例仍连接、`recovery_required=true` 时调用 `recover_download`，传入原设备完整 ID（串口如 `serial:COM5`，蓝牙超时并已确认停止的示例如下）：

```json
{"device_id":"AA:BB:CC:DD:EE:FF","program_stopped_confirmed":true}
```

1. 默认 `allow_reconnect=false`，只尝试原连接恢复。两种协议的回执都没有序号。确认旧命令的回执后，串口重新发送 `select_mode` 并按下方规则判断就绪；蓝牙只清理上次等待的回执，不重新订阅、不重发 `CC 02`。旧回执未收齐、写入结果不明或恢复失败时，不继续下载；若连接仍在，返回 `DISCONNECT_REQUIRED`。
2. 仅当原连接恢复返回 `DISCONNECT_REQUIRED` 时，再询问用户是否允许断开重连。获准后保留上一步参数，另传 `"allow_reconnect":true`，按原方式重连原目标一次。下载返回的 `reconnect_required=true` 不是用户授权。串口再次下载走上面的新请求流程。
3. 恢复仅准备下载通道，不重放程序。核对 `ok=true`、原 ID 和 `device.download_ready=true`，再查当前连接。仅在用户明确要求再次下载时，才用原目标的 `expected_device_id` 调用一次 `download_program`。

### USB 串口协议

使用 115200 波特、8 数据位、无校验、1 停止位（8N1）。打开端口后发送一次 `select_mode`。**连接就绪后，首次及后续上传都直接发送脚本**，不因等待时间或更换坑位重复发送 `select_mode`。每次上传仍需各自的成功回执。仅在下载异常后按恢复流程重新握手，或在断开重连后重新握手。

坑位映射为 `1.py` 至 `5.py`，完整脚本只发一次。以下两行分别为两次操作的线协议示例，不是 MCP 工具参数：

```jsonl
{"command":"select_mode","params":{"mode":"file"}}
{"command":"upload_script","params":{"name":"1.py","script":"print('你好')\n"}}
```

每条命令是 UTF-8 JSON 字符串，末尾追加一个实际的 LF（`\n`），脚本内部换行由 JSON 转义。接收端缓冲到 CRLF（`\r\n`）再解析。

- **握手**：收到独立的 `[0]` 或 `{[0]}` 即可就绪。部分固件不回复 `select_mode`，但每约 100 毫秒上报一次含 37 个整数的数组。至少 3 批完整上报持续 0.6 秒、相邻批间隔不超过 0.35 秒，且没有未收齐的尾行时，允许尝试上传。明确拒绝或异常状态优先，不因日志、静默或单批上报放行。
- **上传**：`download_ready=true` 只表示可发起下载。必须在发送 `upload_script` 后收到独立的 `[0]` 或 `{[0]}` 才报告成功，计 1 包，不做 BLE 分包或 CRC。周期上报不能代替上传确认，也不能判断程序是否在运行。没有确认时不自动重发。

串口状态行格式异常时，`download_program` 可返回 `serial_reply_diagnostic`（脱敏后的结构、长度和分隔符数量）。若上传后出现 `INVALID_STATUS`，请先检查目标坑位，确认已写入时无需重发。

若串口驱动已完整写出命令、等待上传回执超时，同一字段会列出 `write_complete=true`、本次读取字节数 `rx_bytes`、完整周期上报条数 `reports` 和尚未解析的字节数 `pending_bytes`。例如 `rx_bytes=0` 表示本次等待期间没读到数据；`reports>0` 表示有上报，不证明设备接受了脚本。`bytes_sent` 只统计设备已确认的程序字节数。

### BLE 蓝牙协议

每次新建蓝牙连接，先订阅 `0000fff2-0000-1000-8000-00805f9b34fb` 的通知，再向 `0000fff4-0000-1000-8000-00805f9b34fb` 写入两个字节 `CC 02`。该指令不附加 CRC、不等待 FFF2 回执。订阅或写入失败会尝试断开并返回错误。

**同一连接只发一次 `CC 02`**。连续下载、切换坑位、原连接恢复后重试，都直接从本次程序的 `BB 01` 开始包发起下载。开始包携带坑位和程序长度，不能省略或沿用上次回执。断开重连后才重新订阅并切换模式。

程序按 UTF-8 编码，长度为 1–65535 字节。以下每个包都通过 FFF4 写入，必须等 FFF2 单字节通知 `00` 后才继续。

| 包 | 字节顺序 |
| --- | --- |
| 开始 | `BB 01` + 坑位（1 字节）+ 程序总字节数（2 字节）+ CRC16 |
| 数据 | `AA 02` + 最多 500 字节程序数据 + CRC16 |
| 结束 | `BB 02 81 F2`（含 CRC16） |

长度和 CRC 都是高字节在前。CRC 初值 `FFFF`，右移多项式 `A001`，覆盖每包除 CRC 本身外的全部字节。例：1 号坑位、600 字节程序的开始包为 `BB 01 01 02 58 BD 90`。

设备返回 `01` 表示下载失败（`DEVICE_DOWNLOAD_FAILED`），`02` 表示设备端超时（`DEVICE_DOWNLOAD_TIMEOUT`）。本机限制每包写入及等待回执合计最多 5 秒，并限制整次下载时间，任一超时返回 `DOWNLOAD_TIMEOUT`。回执格式异常、写入失败或断连也会立即停止发送。

## 接入 WorkBuddy

市场版读取 [mcp.json](workbuddy/connector/mcp.json) 并加载随包 Skill。先停用旧的独立 MCP 和 Skill，避免重复触发或抢占端口。首次启动需要联网获取指定版本的服务包。

**仅限开发者从源码调试**：也可在 MCP 管理中配置本地 stdio 服务，使用下面的值：

- 名称：`icrobot-connect`
- 命令：在项目目录用 PowerShell 执行 `(Resolve-Path .\.venv\Scripts\python.exe).Path`，填写输出的绝对路径。
- 参数：`-m`、`icrobot_mcp.server`（两个独立参数）

源码调试时另行导入整个 `../skill/icrobot-skill` 文件夹。不要把本机路径写入市场版配置，也不要同时启用两个实例。

可依次在对话中说：

1. “帮我自动连接机器人。”
2. “现在连接的是串口还是蓝牙？可以下载吗？”
3. “给我生成一段显示爱心的代码，先不下载。”
4. “把这段程序下载到 2 号坑位，允许覆盖原程序。”
5. “断开刚才连接的设备。”

MCP 服务显示在线，不等于硬件已连接。连接记录仅存于当前实例内存中；若实例已变化，先确认原连接已释放，再扫描并连接指定设备。不要同时启动多个 MCP 实例抢占同一个设备。

## 工具契约

十个工具的输入和输出结构统一定义在 [schemas.py](src/icrobot_mcp/schemas.py)，状态、阶段、模式及业务错误码统一定义在 [enums.py](src/icrobot_mcp/enums.py)。WorkBuddy 和 Inspector 可通过 `tools/list` 读取各工具的 `inputSchema` 和 `outputSchema`。连接、断开、查询和连接列表共用 `DeviceSnapshot`。连接、状态查询、连接列表和下载结果的顶层 `instance_id` 用于识别服务实例；下载结果也可带 `device` 快照。

所有业务结果均返回 `ok` 和 `mode`（`real`/`mock`）。业务失败返回 `ok=false`、`error.code/message/retryable`；它仍是正常的 MCP 工具响应，调用方必须检查 `ok`。参数类型/schema 错误由 MCP SDK 处理。

| 工具 | 参数 | 返回重点 |
| --- | --- | --- |
| `connect_auto` | 无 | 复用当前连接或先串口后 BLE；连接成功返回 `device`，多台时返回 `candidates` |
| `list_serial_ports` | 无 | `devices`、`count`；每项含 `port`、`device_id`、`vid`、`pid`、`serial_number` 等 |
| `connect_serial` | 枚举返回的 `port`；`timeout=15`，1–60 秒 | `device.transport=serial`、`device.download_ready` |
| `scan_devices` | `timeout=5`，1–30 秒；可选 `name_contains` | `devices`、`count`；每项含 ID、名称、RSSI、广播 UUID 和连接状态 |
| `connect_device` | BLE 扫描返回的 `device_id`；`timeout=15`，1–60 秒 | `device.transport=ble`、`device.download_ready` |
| `download_program` | `program`；可选 `slot=1`（1–5）、`timeout=30`（1–300 秒）、`expected_device_id` | `transport`、`device_id`、`slot`、`bytes_sent`、`packets_sent`、`device_status` |
| `recover_download` | 原设备的 `device_id`；可选 `allow_reconnect=false`、`program_stopped_confirmed=false` | 尝试恢复下载通道，检查 `device.download_ready`；不发送程序 |
| `disconnect_device` | `device_id` | 是否确认断开；失败保留句柄供重试 |
| `get_device_status` | `device_id` | 单设备当前状态及断线原因 |
| `list_connections` | 无 | `active_transport`、`active_device_id`、本进程连接历史、`connected_count`、`max_connections=1` |

设备 ID 使用返回的完整字符串，不用序号或名称替代。候选缓存有效期见 `cache_ttl_seconds`；重新扫描会替换对应通道的旧列表，扫描失败也会使其失效。空列表是正常扫描结果。

- `mode` 区分真机和模拟；快照中的 `transport` 区分串口与 BLE。`devices` 包含已断开的历史记录，不能用其长度判断在线数。先看 `connected_count`、`active_transport` 和 `active_device_id`，再核对快照。
- 连接状态为 `connecting`、`connected`、`verifying`、`disconnected` 或 `disconnect_failed`。`state_changed_at` 为连接状态变化时间（UTC）。连接失败查看 `stage`（`connect` 或 `download_mode`）及 `cleanup_complete`。断开未确认时不能切换或下载。重复连接已就绪的同一目标会复用；换目标前须先断开原连接。
- 两种连接共用操作锁，忙时新下载返回 `BUSY`。状态查询可以读取 `download_state`（`idle`、`downloading`、`succeeded`、`failed`、`recovering`）、`recovery_required`、`last_download_error`（错误码或 `null`）和 `last_download_stage`。`protocol_verified` 仅表示本次连接曾完整下载成功。
- 下载失败查看 `stage` 和 `error.code`。串口 `download_mode` 失败表示本次尚未上传；`upload` 若无有效回执，写入结果未知，即使 `bytes_sent=0` 也不例外。BLE 为 `start`、`data`、`end`。下载尚未开始就被拒绝时没有 `device_status`；已开始但没有有效状态码时为 `null`。不要把 BLE 的失败码含义套用到串口。

## 测试与模拟

```powershell
uv run pytest -q
```

测试使用模拟设备，覆盖两种协议、Python 模块和 Inspector 的 stdio MCP 调用，以及 WorkBuddy 打包配置。打包后的实际 `npx` 启动另用 [离线测试脚本](scripts/test_package.py) 验证，不连接真实硬件。

WorkBuddy 模拟测试时在 MCP 启动参数末尾加入 `--mock`。正式连接时移除该参数；真机故障不会自动降级为模拟成功。

## 真机验收

使用不带 `--mock` 的 MCP 配置，核对 `mode=real` 和设备标识：

1. 仅接入目标 USB 串口，调用 `connect_auto`，检查 `transport=serial` 和 `download_ready=true`。找不到时检查数据线、驱动及 VID；被占用时关闭其他串口程序。使用可覆盖的坑位测试下载，确认上传回执，再断开并拔线。
2. 确认没有匹配的 USB 串口，开启电脑蓝牙和设备 BLE 广播，再调用 `connect_auto`，检查 `transport=ble`。关闭设备电源，再查询确认断线；重启设备、重新扫描并重连；最后调用断开并确认。

若扫描成功但列表为空，先清空名称筛选条件，再确认固件在 BLE 广播或扫描响应中包含上述服务 UUID。仅在连接后的 GATT 服务表中提供该服务不会被扫描到。若扫描报错，检查蓝牙权限和适配器。若连接失败，检查设备是否被其他程序连接，并重新扫描。
