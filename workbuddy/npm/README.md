# ICRobot Connect

Windows x64 本地 MCP 服务，通过 USB 串口或 BLE 蓝牙连接 ICRobot 教学机器人、查询连接状态和下载设备程序。服务使用标准输入输出，不启动 HTTP 服务。安装包内含 Python 运行环境，不需要另装 Python。

在 WorkBuddy 连接器中点击连接后，可先询问“机器人现在连接了吗？”检查状态。需要 USB 数据线和串口驱动，或支持低功耗蓝牙的适配器。使用前请关闭占用设备的其他软件。

程序下载可能覆盖设备中原有程序，未指定时默认写入 1 号坑位。下载不会自动运行程序。连接器不能代替急停；若设备正在运行，请先手动停止。调试时可在启动参数末尾加入 `--mock`，使用模拟设备。

Local stdio MCP server for Windows x64. Use USB serial or BLE to connect to an ICRobot, check connection status, and upload programs. Uploads default to slot 1 and can overwrite an existing program. Use `--mock` for hardware-free testing.
