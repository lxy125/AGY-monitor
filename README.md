# AGY Monitor

零侵入（免修改 `app.asar`）、跨客户端升级持久可用的 **Antigravity 悬浮窗监控小插件**，用于实时监听会话 **TPS（生成速度）**、**TTFT（首字延迟）**、**上下文窗口占用**、**Token 缓存命中率** 与 **模型剩余额度**。

## 为什么做独立悬浮窗？

Antigravity 桌面客户端更新频繁，每次更新都会覆盖 `resources/app.asar`。`AGY Monitor` 直接连接 Antigravity 本地 LanguageServer 守护进程（`~/.gemini/antigravity/daemon/hub_*.json`），**无需修改任何客户端文件、无需开启 CDP 调试端口、无需第三方依赖**，客户端升级后依然即开即用。

## 核心特性

- **双形态悬浮窗**
  - **迷你悬浮胶囊（Compact Capsule）**：置顶常驻单行胶囊，实时显示运行状态灯、Streaming TPS、TTFT、上下文占比与当前模型剩余配额。
  - **展开监控看板（Expanded HUD）**：展示大号 Stream TPS、端到端总速度、最近 24 次调用的 **TPS 实时折线图**、均值/峰值统计、输出拆分（正文 + 思考）、输入/缓存命中率、上下文构成明细以及模型配额池倒计时。
- **自动重连与多会话切换**：自动发现最新的运行中会话，支持锁定特定会话（`📌`）或一键切换最近会话（`⇄`）。
- **人性化交互**：任意拖动位置并自动记忆、Windows 11 原生圆角、3 档透明度循环（`◐`）、置顶开关（`⌃`）、右键快捷菜单。
- **零外部依赖**：仅使用 Python 3.10+ 标准库与内置 `tkinter`。

## 快速启动

### 方式一：Windows 一键启动（无黑框）

双击运行仓库根目录下的 `launch.bat`，或命令行传入参数启动：

```bat
launch.bat --compact
```

### 方式二：Python 命令启动

```bash
# 启动完整悬浮窗
python -m agy_monitor

# 以迷你胶囊模式启动
python -m agy_monitor --compact

# 仅在终端打印一次当前实时监控快照
python -m agy_monitor --once

# 以 JSON 格式输出当前快照（便于脚本集成）
python -m agy_monitor --json
```

## 工作原理

1. 扫描 `~/.gemini/antigravity/daemon/hub_*.json` 并检测存活进程 PID，按最新活跃时间连接本地回环 `LanguageServerService`。
2. 轮询 `GetAllCascadeTrajectories` 与 `GetCascadeTrajectoryGeneratorMetadata` 计算流式 TPS、端到端 TPS、TTFT、上下文窗口占用与 Token 明细。
3. 周期性拉取 `GetUserStatus` 汇总模型配额池剩余百分比与重置倒计时。

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## License

MIT
