#!/usr/bin/env node
"use strict";

const { spawn } = require("node:child_process");
const { join } = require("node:path");

if (process.platform !== "win32" || process.arch !== "x64") {
  console.error("ICRobot Connect 需要 Windows x64。");
  process.exit(1);
}

// 从 npm 包本身定位服务。标准输出只用于 MCP，不能写启动信息。
const service = spawn(join(__dirname, "bin", "icrobot-connect.exe"), process.argv.slice(2), {
  stdio: "inherit",
  windowsHide: true,
  shell: false,
});
service.on("error", (error) => {
  console.error("无法启动 ICRobot Connect：", error.message);
  process.exitCode = 1;
});
service.on("exit", (code) => { process.exitCode = code ?? 1; });
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.once(signal, () => {
    if (service.exitCode === null && !service.killed) service.kill(signal);
  });
}
