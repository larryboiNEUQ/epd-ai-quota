# epd-ai-quota

跨平台（macOS + Windows）Python CLI 与可扩展多页面电子墨水屏 Hub，支持将 **Antigravity (`agy`) / Codex (`codex`)** 实时配额看板、本地静态图片（Lab Floyd-Steinberg 三色抖动）以及固件内置日历/时钟模式推送至 400×300 黑/白/红三色 `tsl0922/EPD-nRF5` BLE 屏幕。

提供两个等价 CLI 入口：`epd-quota` 与 `epd-screen`。

## 环境要求

- Python `>= 3.11`
- 使用 `quota` 动态页面时需已登录 [`agy`](https://antigravity.google) 与 [`codex`](https://github.com/openai/codex) CLI
- 400×300 黑白红三色 `EPD-nRF5` 设备（默认广播名称：`NRF_EPD_7836`）

## 安装

### macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
```

### Windows (PowerShell)

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest -v
```

## 三种使用模式

### 1. 动态页面模式（默认 `quota`）

```bash
epd-screen --list-pages
epd-screen --page quota --preview-only --preview preview-quota.png
epd-screen --page work --preview-only --preview preview-work.png
epd-quota --device NRF_EPD_7836
```

`ai-quota` 为 `quota` 的别名；`work`（别名 `cursor`、`work-quota`）在保留 AGY `Gemini Models` 与 `Codex` 的同时将 `Claude & GPT` 替换为本地 Cursor Enterprise 月度美元消费与按剩余工作日动态均摊的今日额度；未指定目标参数时默认运行配置文件中的 `default_page`（未配置则为 `quota`）。

### 2. 静态图片模式（`--image`）

自动读取 EXIF 方向，按 `cover`（居中裁切铺满）或 `contain`（白底留边完整放入）缩放到 400×300，调整对比度后使用 CIE Lab Floyd-Steinberg 三色抖动（可用 `--no-dither` 关闭）量化为黑/白/红平面：

```bash
epd-screen --image ./photo.jpg --preview-only --preview preview-image.png
epd-screen --image ./photo.jpg --fit contain --contrast 1.2 --device NRF_EPD_7836
epd-screen --image ./diagram.png --no-dither --device NRF_EPD_7836
```

### 3. 固件内置日历 / 时钟模式（`--firmware-mode`）

通过 BLE 发送 `0x20` `SET_TIME` 指令（附带当前本地 Unix 时间戳、时区偏移及目标模式 `MODE_CALENDAR=1` / `MODE_CLOCK=2`），无需再打开网页工具即可切换回固件原生画面：

```bash
epd-screen --firmware-mode calendar --device NRF_EPD_7836
epd-screen --firmware-mode clock --device NRF_EPD_7836
```

## 多设备 / 家与公司本地配置

默认会读取 `~/.config/epd-ai-quota/config.toml`（文件不存在时自动忽略），也可通过 `--config <path>` 指定配置文件，方便在家/公司不同电脑切换设备名、默认页面或 CLI 路径：

```toml
device = "NRF_EPD_7836"
default_page = "quota"
timeout = 30
if_changed = false
min_delta = 3
min_delta_dollars = 0.0
max_age = 0
# agy_bin = "/opt/homebrew/bin/agy"
# codex_bin = "/opt/homebrew/bin/codex"
# battery = "95%"
```

优先级：`命令行参数 > 配置文件 > 内置默认值`。

## CLI 参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--page <name>` | `quota` | 渲染并上传已注册的动态页面（与 `--image` / `--firmware-mode` 互斥） |
| `--list-pages` | `false` | 列出所有已注册动态页面并退出 |
| `--image <path>` | 无 | 渲染并上传本地静态图片（与 `--page` / `--firmware-mode` 互斥） |
| `--no-dither` | `false` | 关闭 `--image` 的 Lab Floyd-Steinberg 抖动，改用直接阈值量化 |
| `--fit <cover\|contain>` | `cover` | 静态图片缩放裁切模式（`cover` 居中裁切，`contain` 白底居中填充） |
| `--contrast <float>` | `1.1` | 静态图片量化前对比度系数 |
| `--firmware-mode <calendar\|clock>` | 无 | 发送 `0x20 SET_TIME` 切回固件内置日历或时钟模式 |
| `--device <name>` | `NRF_EPD_7836` | 要扫描并连接的 BLE 设备名称 |
| `--preview <path>` | 无 | 保存渲染后的 400×300 BWR PNG 预览图 |
| `--preview-only` | `false` | 仅渲染并输出 PNG 预览图，不连接蓝牙（不可与 `--firmware-mode` 同用） |
| `--battery <text>` | 无 | 手动指定头部电量文本（如 `2.9V` 或 `95%`） |
| `--agy-bin <path>` | 自动解析 | 显式指定 `agy` 可执行文件路径（或环境变量 `AGY_BIN`） |
| `--codex-bin <path>` | 自动解析 | 显式指定 `codex` 可执行文件路径（或环境变量 `CODEX_BIN`） |
| `--config <path>` | `~/.config/epd-ai-quota/config.toml` | 指定 TOML 配置文件路径 |
| `--timeout <sec>` | `30` | 子进程与 BLE 扫描/传输阶段超时秒数 |
| `--if-changed` / `--no-if-changed` | `false` | 仅在内容发生显著变化时连接 BLE 刷屏，否则跳过 |
| `--force` | `false` | 即使启用 `--if-changed` 也强制刷屏 |
| `--min-delta <pct>` | `3` | `--if-changed` 模式下触发刷屏的最小配额百分比变化 |
| `--min-delta-dollars <float>` | `0` | `--if-changed` 模式下触发刷屏的最小美元消费变化（`0` 表示禁用，仅按 `--min-delta` 百分比触发） |
| `--max-age <sec>` | `0` | `--if-changed` 模式下最长未刷新强制心跳秒数（`0` 表示禁用；例如设为 `3600` 可每小时心跳刷新） |
| `--state-file <path>` | `~/.cache/epd-ai-quota/<device>.json` | 自定义设备当前屏幕状态缓存文件路径 |
| `--help`, `-h` | 无 | 显示帮助信息 |

## 定时自动刷新（变化才刷屏）

默认每 **30 分钟** 轮询一次本地配额并启用 `--if-changed`：仅当发生首次运行、切换显示目标（如从固件日历切回配额页）、跨天、配额重置上升、跨越 30% 低电量阈值或任一项变化 ≥ `--min-delta`（默认 3%）时，才唤醒蓝牙并刷新墨水屏（`--max-age` 默认为 `0`，即禁用定期强制心跳刷新，可设为大于 `0` 开启）；其余轮询直接本地跳过，省电且减少闪屏。静态图片仅在首次推送、切换目标或像素内容变化时刷新。

### macOS (`launchd`)

1. 先在终端手动运行一次 `epd-screen --device NRF_EPD_7836`，在系统弹窗中允许蓝牙权限。
2. 安装默认每 30 分钟（`1800` 秒）轮询一次且带 `--if-changed` 的 LaunchAgent（支持 `--page` / `--image` / `--task-suffix` / `--no-if-changed`）：

   ```bash
   chmod +x scripts/install_launchd.sh
   ./scripts/install_launchd.sh --device NRF_EPD_7836 --interval 1800 --yes
   # 示例：为静态图片另建一个独立定时任务
   ./scripts/install_launchd.sh --device NRF_EPD_7836 --image ~/Pictures/desk.jpg --task-suffix photo --interval 3600 --yes
   ```

3. 查看日志或卸载：

   ```bash
   tail -f ~/Library/Logs/epd-ai-quota.log
   ./scripts/install_launchd.sh --uninstall
   ```

### Windows (`Task Scheduler`)

在 PowerShell 中执行（默认每 30 分钟且启用 `--if-changed`，支持 `-Page` / `-Image` / `-TaskSuffix` / `-NoIfChanged`）：

```powershell
.\scripts\install_task_scheduler.ps1 -Device NRF_EPD_7836 -IntervalMinutes 30
# 示例：指定页面或后缀
.\scripts\install_task_scheduler.ps1 -Device NRF_EPD_7836 -Page quota -TaskSuffix quota -IntervalMinutes 30
# 卸载：
.\scripts\install_task_scheduler.ps1 -Uninstall
```

## 新增动态页面

1. 在 `src/epd_ai_quota/pages/` 下新建模块（例如 `weather.py`），使用 `epd_ai_quota.imaging` 中的 `EPD_WIDTH`、`EPD_HEIGHT`、`FontBook`、`quantize_and_pack_bwr` 和 `image_to_png_bytes` 绘制 400×300 BWR 画面。
2. 实现 `render_fn(ctx: PageContext) -> RenderedEpdImage`（如需预先联网抓取数据，可额外提供 `prepare_fn(ctx: PageContext) -> PageContext` 在 BLE 连接前完成抓取），并调用 `register_page(PageDefinition(...))`。
3. 在 `src/epd_ai_quota/pages/__init__.py` 末尾导入该模块即可自动注册到 `--list-pages` 与 `--page`。
