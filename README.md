# epd-ai-quota

跨平台（macOS + Windows）Python CLI，实时获取 **Antigravity (`agy`)** 与 **Codex (`codex`)** 的配额余量，渲染为 400×300 黑/白/红三色墨水屏看板，并通过 BLE 上传至 `tsl0922/EPD-nRF5` 电子价签屏幕。

## 环境要求

- Python `>= 3.10`
- 已登录 [`agy`](https://antigravity.google) CLI（`agy -p /usage --output-format json`）
- 已登录 [`codex`](https://github.com/openai/codex) CLI（`codex app-server`）
- 400×300 黑白红三色 `EPD-nRF5` 设备（默认广播名称：`NRF_EPD_7836`）

## 安装与使用

### macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

pytest -v
epd-quota --preview-only --preview preview.png
epd-quota --device NRF_EPD_7836
```

### Windows (PowerShell)

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

pytest -v
epd-quota --preview-only --preview preview.png
epd-quota --device NRF_EPD_7836
```

## CLI 参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--device <name>` | `NRF_EPD_7836` | 要扫描并连接的 BLE 设备名称 |
| `--preview <path>` | 无 | 保存渲染后的 400×300 BWR PNG 预览图 |
| `--preview-only` | `false` | 仅抓取配额并生成 PNG，不连接蓝牙 |
| `--battery <text>` | 无 | 手动指定头部电量文本（如 `2.9V` 或 `95%`） |
| `--agy-bin <path>` | 自动解析 | 显式指定 `agy` 可执行文件路径（或环境变量 `AGY_BIN`） |
| `--codex-bin <path>` | 自动解析 | 显式指定 `codex` 可执行文件路径（或环境变量 `CODEX_BIN`） |
| `--timeout <sec>` | `30` | 子进程与 BLE 扫描/传输阶段超时秒数 |
| `--help`, `-h` | 无 | 显示帮助信息 |

可执行文件查找顺序：CLI 参数 → `AGY_BIN` / `CODEX_BIN` 环境变量 → `PATH` → 平台常用目录（macOS/Linux 为 `~/.local/bin`、`/opt/homebrew/bin`、`/usr/local/bin`；Windows 为 `%USERPROFILE%\.local\bin`、`%APPDATA%\npm`、`%LOCALAPPDATA%` 等）。

## 电量显示说明

`tsl0922/EPD-nRF5` 上游固件默认不通过 BLE 广播电池电压，本工具不会伪造电量读数：

- 若设备固件暴露标准 BLE Battery Service（`0x180F` / 特征 `0x2A19`），`epd-quota` 会自动读取并在顶部栏显示白色电池图标与百分比。
- 否则若传入 `--battery` 参数，则在顶部栏显示指定电量文本与图标。
- 两者均无时，顶部栏不显示电量，底部右侧显示设备名及实时 BLE RSSI（例如 `NRF_EPD_7836 · -58dBm`）。

## 定时自动刷新

### macOS (`launchd`)

1. 先在终端手动运行一次 `epd-quota --device NRF_EPD_7836`，在系统弹窗中允许蓝牙权限。
2. 安装默认每 30 分钟运行一次的 LaunchAgent：

   ```bash
   chmod +x scripts/install_launchd.sh
   ./scripts/install_launchd.sh --device NRF_EPD_7836 --interval 1800 --yes
   ```

3. 查看日志或卸载：

   ```bash
   tail -f ~/Library/Logs/epd-ai-quota.log
   ./scripts/install_launchd.sh --uninstall
   ```

### Windows (`Task Scheduler`)

在 PowerShell 中执行（默认每 30 分钟刷新一次）：

```powershell
.\scripts\install_task_scheduler.ps1 -Device NRF_EPD_7836 -IntervalMinutes 30
# 卸载：
.\scripts\install_task_scheduler.ps1 -Uninstall
```

## 恢复内置日历时钟模式

上传图片会发送 `0x05` (`REFRESH`)，使 `EPD-nRF5` 固件进入 `MODE_PICTURE` 模式以持久保留配额画面。若需恢复原厂日历时钟，打开官方 Web Bluetooth 工具（<https://tsl0922.github.io/EPD-nRF5/>），连接设备并点击 **Calendar / Sync Time**（发送 `0x20` `SET_TIME` 切回 `MODE_CALENDAR`）。
