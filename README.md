# Auto GBP

基于 Python、OpenCV 和 Windows 窗口捕捉的音游自动输入原型，面向 MuMu 模拟器中的七轨游戏画面。支持顶部或底部区域识别，按人工校准的延迟调度键盘或多点触摸输入，并提供实时预览、判定文字监测与离线录制回放工具。

支持普通音符、黄色音符、绿色长押/滑条及粉色 flick：
- **触摸后端（`touch`，推荐）**：通过 ADB 控制通道（`scrcpy-server`）注入真多点触摸，支持点击、长押、连续滑条与向上 flick。独立仓库为 Git submodule [adb_gbp_touch](https://github.com/Alex-J4096/adb_gbp_touch)，接入前可先按 [模块独立测试说明](adb_gbp_touch/README.md#独立测试) 完成验证。
- **键盘后端（`keyboard`）**：发送 Windows 按键，绿色换轨采用实验性双键交接，flick 使用模拟器预设手势宏。

## 环境与准备

- Windows，Python 3.11 或更新版本，使用 `uv` 管理依赖。
- MuMu 模拟器，游戏参考分辨率为 **1600×900**。
- 默认传统捕获需要窗口可见且未被遮挡，真实输入要求 MuMu 在前台。需要后台运行时，请选择 MuMu SDK 截图和触摸输入。
- 使用键盘模式时，在模拟器内配置以下键位，从左到右对应七条轨道；触摸模式不需要键盘映射。

| 轨道 | 1 | 2 | 3 | 4 | 5 | 6 | 7 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 普通点击 / 长押 | a | s | d | f | j | k | l |
| flick 手势宏 | q | w | e | r | u | i | o |

键盘模式 flick 的方向、距离和速度由 MuMu 手势宏决定。Android 的 240 DPI 不影响截图像素坐标；Windows 客户区若包含除 MuMu 顶栏以外的黑边或侧栏，需通过 `--crop` 手动指定完整游戏画面。

## 快速开始

### 获取项目和依赖

```powershell
git clone --recurse-submodules https://github.com/Alex-J4096/auto-gbp.git
cd auto-gbp
uv sync --locked
```

已有仓库拉取更新后，运行：

```powershell
git submodule update --init --recursive
uv sync --locked
```

`uv sync` 不会下载 Git 子模块；GitHub 的主仓库 ZIP 通常不含子模块内容，推荐使用上述克隆命令。Python 导入仍是 `from adb_gbp_touch import ...`，无需另外 pip 安装。

### 终端设置界面（推荐）

安装依赖后运行：

```powershell
uv run python -m auto_gbp
```

界面使用 Textual，从仓库根目录的 `config.toml` 读取并填入设置，按 **常用、触摸输入、识别与性能、长押与滑条、Flick、随机偏移、判定日志、底部识别、高级/旧项** 分组：
- 「常用」页集中窗口匹配、输入后端、真实输入/日志开关、预览开关、识别模式以及核心延迟。
- 仅在特定模式生效的参数标有 `[仅键盘]` 或 `[仅预览]`，并根据当前所选后端/模式自动灰显未生效项。
- 支持鼠标点击、滚轮、Tab / Shift+Tab 切换控件、空格切换开关和下拉选择。可选输入框清空表示恢复自动值，必填项为空会阻止启动。
- 底部操作：运行（`Ctrl+R`，仅本次生效）、保存并运行（`Ctrl+S`，写入配置）、取消（`Ctrl+Q`）。真实输入开启时会弹出二次确认框，可按 `Esc` 返回修改。TUI 退出并恢复终端后才进入主程序。

推荐在 Windows Terminal 中使用；若终端不支持交互控件，可用 `uv run python -m auto_gbp.launcher --plain` 回退到编号菜单。可用 `--config my_config.toml` 指定其他配置文件。

配置文件使用 `[settings]` 表，键名为命令行参数名将连字符替换为下划线；未填写的项目使用程序默认值。可复制 `config.example.toml` 为 `config.toml`，或直接在 TUI 保存配置。保存会重写配置（不保留手写注释）；运行中的热键调整不会自动保存。

### 后台截图

在「常用 → 截图方式」选择 **MuMu SDK（后台截图）**。默认读取多开器实例 0 的主屏 0。使用 64 位 Python 和模拟器自带的 `external_renderer_ipc.dll`，无需另装 SDK 或编译器。安装目录留空会读取 Windows 注册表，也可以手填包含 `nx_device` 或 `shell` 的 MuMu 根目录。

首次运行建议先关闭「发送真实输入」，打开预览，按 `4` 核对游戏画面。也可直接运行以下命令测试截图。

```powershell
uv run python -m auto_gbp.live_preview --capture-backend mumu --mumu-instance 0 --mumu-display 0 --preview
```

- SDK 使用 Android 原图，忽略窗口裁剪和顶栏补偿。遮挡和最小化不主动暂停采集，实际更新速度取决于模拟器和游戏是否持续渲染。切换截图方式后请重新核对延迟。
- SDK 配合 `touch` 和真实输入时，切换窗口后仍会发送触摸。请确认 ADB 地址和截图实例一致。触控只支持主屏，截图尺寸必须与 `touch_size` 一致。默认按 F10 暂停或恢复，F11 退出。键盘真实输入始终需要指定窗口聚焦。
- 初次检测到画面变化前或画面采样点连续 350 ms 未变化时，状态显示 `STALE`，暂停动作并清空待发送事件。静止菜单也会触发，画面更新后自动恢复。截图失败或分辨率变化时退出，不自动切换至桌面截图。
- 选择「传统捕获（桌面区域）」或 `--capture-backend screen` 即可恢复旧行为。旧配置不需要修改。

### 触摸输入模式

在 TUI「常用」将输入后端设为 `touch`，并在「触摸输入」页设置 ADB 路径、实例地址、scrcpy 3.3.3 服务端路径、Android 当前横屏尺寸及触摸参数；或直接命令行运行：

```powershell
uv run python -m auto_gbp.live_preview --title "MuMu安卓设备" --output-backend touch --adb-serial 127.0.0.1:5555 --touch-server tools/scrcpy-win64-v3.3.3/scrcpy-server --touch-size 1920 1080 --touch-delay-ms 335 --send-keys --key-log
```

- `--touch-delay-ms` 默认 `0`（待校准），覆盖 top/bottom 的键盘延迟；运行时可用 `F6～F9` 实时微调。建议先关闭随机偏移并在简单谱面校准。
- `--send-keys` 同时控制触摸与键盘真实输出；不加时仅 dry-run，不连接 ADB。
- 触点坐标由 `key-x / 1600`、`judgment-y / 900` 比例映射到 `touch-size`（填 Android 横屏分辨率，如 `1920 1080`），运行中不要旋转设备。
- 每条长押动态分配独立触点，连续滑条按观察线绿条位置映射移动原触点；普通收尾优先采用两帧确认的尾节点，否则走绿条消失确认。
- 触摸 flick 参数：`--touch-flick-duration-ms`（默认 **40ms**）、`--touch-flick-distance`（默认 **120**，900 高基准）、`--touch-flick-delay-ms`（空值跟随 `touch-delay-ms`）。
- 触摸 flick 滑动到终点后保留短暂端点驻留（18ms）再抬起，双押/多指同时 flick 自动错峰 2ms，降低 Android / `scrcpy-server` 同毫秒多指事件冲突；长押尾 flick 复用原触点向上滑动后抬起，已丢失触点的尾 flick 不补造新手指。
- 暂停或退出会取消待发送动作并释放全部触点。传统捕获在失焦或最小化时也会执行此操作。ADB 仅在启动时准备服务，运行中通过持久连接发送。

### 直接命令行运行

`auto_gbp/live_preview.py` **不会读取启动器的 `config.toml`**，直接使用命令行参数与默认值：

```powershell
# 先打开预览检查画面与识别结果（不发送真实输入）
uv run python -m auto_gbp.live_preview --preview

# 键盘模式真实输出
uv run python -m auto_gbp.live_preview --send-keys
uv run python -m auto_gbp.live_preview --send-keys --key-log
```

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--title` | `MuMu` | 窗口标题子串匹配（多窗口请用 `--hwnd`） |
| `--region` / 预览 | `top` / 关闭 | 顶部模式无预览仅截取顶部小区域 |
| `--output-backend` / `--input-mode` | `keyboard` / `vk` | 输入后端与键盘发送方式 |
| `--delay-ms` / `--touch-delay-ms` | `350` / `0` ms | 人工校准延迟，随游戏速度与环境变化 |
| `--green-holds` / `--green-slides` / `--flicks` | 开启 | 可用 `--no-...` 分别关闭 |
| `--green-tail-release-ms` | `0` ms | 普通长押尾额外释放缓冲（范围 0～200ms） |
| `--touch-flick-duration-ms` / `--touch-flick-distance` | `40` ms / `120` | 触摸 flick 滑动时长与向上距离 |
| `--hold-ms` / `--flick-hold-ms` / `--flick-tail-release-ms` | `30` ms | 键盘点击、宏键保持与尾 flick 释放间隔 |
| `--fps` / `--process-width` / `--cv-threads` | `60` / `800` / `2` | 采集上限、缩放宽度与 OpenCV 线程数 |
| `--send-keys` / `--key-log` / `--timing-jitter` / `--judgment-monitor` | 关闭 | 需显式开启 |

### 常用命令

```powershell
# 列出可见窗口及 HWND / 手动裁剪客户区物理像素
uv run python -m auto_gbp.live_preview --list
uv run python -m auto_gbp.live_preview --hwnd 0x123456 --preview --crop 0 0 1600 900

# 仅普通音符（关闭长押和 flick）
uv run python -m auto_gbp.live_preview --send-keys --no-green-holds --no-flicks

# 键盘单键测试（等待 3 秒切回 MuMu）
uv run python -m auto_gbp.live_preview --send-keys --test-key f
uv run python -m auto_gbp.live_preview --send-keys --test-key r
```

### 底部识别模式（实验性）

在 TUI「常用」将识别模式设为 `bottom`，并在「底部识别」页调整 `--bottom-delay-ms`（默认 `0ms`，不沿用顶部延迟）、`--bottom-flick-delay-ms`、`--lower-band`（默认 `480 700`）与 `--lower-observation-y`（默认 `600`）。底部节点更大但提前量更少，易受判定文字与光效遮挡，使用前建议 `--preview` 检查刻度对齐。

## 预览与快捷键

全局快捷键无需切出 MuMu（加 `--no-hotkeys` 禁用全部全局热键）：

| 按键 | 功能 |
| --- | --- |
| `F6` / `F7` | 当前延迟 −50 / +50ms |
| `F8` / `F9` | 当前延迟 −10 / +10ms |
| `F10` | 暂停 / 恢复 |
| `F11` | 退出 |
| `Ctrl+Shift+F12` | 弹出保存框导出本次运行的 key 日志 |

预览窗口聚焦时：`1` 特征图、`2` 原图标注、`3` 过滤像素、`4` 原始捕捉、`[` / `]` 调节延迟 −/+10ms、空格暂停、`Q` / `Esc` 退出。

## 校准与工作方式

### 顶部双线识别、MuMu 顶栏补偿与运动模型

顶部模式默认在参考画面 `top_band`（CLI 默认 `80～240`，`config.example.toml` 为 `80～260`）中央梯形区域做颜色分割与连通域检测，音符在预识别线 `y=160` 记录跨线时间，在确认线 `y=200` 确认后安排输入。到期时刻仍以预识别线跨线时刻加延迟计算，设为 `--confirmation-y 0` 可退回单线。

关闭预览时，顶部和底部模式复用缩放画布与检测缓冲区。每帧先定位可能含音符的区域，再分色筛选。去噪后只对非空区域做连通域统计，坐标还原到整帧。滑条仍在完整检测带内取样，以保留较暗的绿条和音符上下方的连接信息。这些优化自动生效，无需调整观察线或检测范围。

| 参数 | 默认值 | 用途 |
| --- | --- | --- |
| `--top-band Y1 Y2` | `80 240` | 顶部检测范围（双线模式建议下界 ≥ 240～260） |
| `--observation-y` | `160` | 预识别线，延迟校准起点 |
| `--confirmation-y` | 自动（200） | 确认线；设为 `0` 关闭双线 |
| `--lane-spacing` | `43` | 观察线轨距；MuMu 顶栏窗口自动换算 |
| `--judgment-y` | `738.52` | 配置的底部判定线高度 |
| `--key-x` | `243 434 619 800 983 1169 1353` | 底部七键 x 坐标（1600 宽基准） |

- **MuMu 顶栏纵横向统一补偿**：窗口标题含 `MuMu`、`touch-size` 为 16∶9、未指定 `--crop` 且客户区多出高度占总高 1.5%～8% 时，`frame_geometry()` 将 `top_band`、`observation_y`、`confirmation_y`、`judgment_y` 与消失点统一映射到真实 16∶9 游戏坐标系，避免顶栏导致观察线在游戏内上移和窗口缩放引起延迟漂移。启动日志 `[geometry]` 会打印实际换算后的 `pitch`、`obs_y`、`conf_y`、`vanishing_y`。若存在上下黑边或侧栏，请改用 `--crop` 并重新核对延迟。
- **高精度定时与防抖**：调度线程启用 Windows 1ms 系统时钟分辨率（`timeBeginPeriod(1)`）并在到期前最后 3ms 自旋等待，显著降低 Windows 默认 ~15.6ms 唤醒抖动；跟踪器对 DWM 重复静止帧去重，防止跨线时间戳后移。
- **指数透视曲线与掉帧补判**：速度估计与断帧回推采用 GBP 垂直指数透视模型 `log(y - spawn_y)`；普通点击与独立 flick 均支持停滞/掉帧补判（延迟 ≥ 200ms 且超过 120ms 无新帧时校验稳定轨迹）。
- **相邻双押拆分与双押尾 flick**：相邻两轨同色音符（含双押 flick/tap/hold）因宽度重叠合并为一个连通域时自动按两轨中心拆分；双押尾 flick 排除已占用长押并按最近距离消歧。
- **长押与滑条**：默认 `--green-gap-ms 60`、`--green-tail-release-ms 0`、`--max-hold-ms 15000`、`--flick-tail-guard-ms 250`。触摸模式下直线长押尾可提前确认释放；gap 回退不再在已偏晚的 gap 时刻上重复叠加尾缓冲。

校准时先关闭随机偏移并用低密度谱面测试：整体偏 FAST 增大延迟，整体偏 SLOW/LATE 减小延迟。开启 `--preview` 时可使用底部辅助测速（`--bottom-band 650 775`、`--bottom-offset 24`）作为参考，但程序不会自动修改延迟。

## 可选：随机时间偏移

```powershell
uv run python -m auto_gbp.live_preview --send-keys --timing-jitter --jitter-mean-ms 5 --jitter-sigma-ms 21.5
```

默认关闭。开启后从截断于 `[−83, +100]ms` 的正态分布采样并叠加到基础延迟（`σ=0` 为固定偏移，`--jitter-seed` 可复现采样）。按 Perfect `[−33, +50]ms` 计算，默认 `μ=+5, σ=21.5` 对普通点击/长押头的理论 Perfect 比例约 94.33%（假设基础误差为零）。

- **关闭随机偏移时**：所有音符与动作均不施加偏移或上下限钳制（偏移严格为 0）。
- **开启随机偏移时**，按音符类型约束最终偏移：

| 动作 | 开启随机偏移时的策略 |
| --- | --- |
| 普通点击、长押头 | 从正态分布各采样一次（同一长押共享原始采样） |
| 独立 flick | 不采样，保持 `offset=+0.0ms` |
| 换轨节点按下、配对旧键交接（仅键盘） | 将共享偏移限制在 `+20～+60ms`，保持原有重叠间隔 |
| 普通长押尾 | 将共享偏移限制在 `0～+20ms`（另加 `green-tail-release-ms`） |
| 长押尾 flick | 不继承长押随机值，限制在 `+20～+50ms`（触摸模式固定为 `+20ms`） |

## 判定日志监测、日志格式与排错

### 判定日志监测

在 TUI「判定日志」页开启，或命令行加 `--judgment-monitor --key-log`。默认区域 `--judgment-roi 640 580 320 110`（1600×900 基准）。

- 无预览的 top/bottom 模式从同帧提取音符区和判定文字区。判定线程默认上限 60 FPS，本帧音符处理和调度完成后唤醒，队列仅保留最新帧。暂停时停止采样，传统捕获在失焦或最小化时也会停止采样。
- 内置真实截图模板 **MISS、PERFECT、GREAT**（暂不含 GOOD/BAD/FAST/SLOW），可用 `--judgment-templates 目录` 替换。连续两帧匹配确认后记录一次 `[judgment]`，作为定位 Miss/Great 时段的辅助日志，不等同于游戏结算统计。

### 运行日志与导出

日志异步输出，队列满时丢弃而不阻塞调度线程。按 **`Ctrl+Shift+F12`** 可随时弹出保存框导出当前已记录的 key 日志（包含 `[session]`、`[touch-sent]`、`[send-down]`、`[send-up]`、`[dry-run]`、`[tail-plan]`、`[judgment]`、`[control]`、`[delay]` 等，不含逐帧识别或 `[status]`）。

- 开启 `--timing-jitter` 时，不再输出独立的 `[timing-offset]` 刷屏行，而是将实际偏移直接内联在事件日志的 `offset=+X.Xms` 字段中（每帧 `hold-move` 和普通 `up` 不输出）；`[session]` 行记录 `jitter=on(...)` / `jitter=off`。
- 无预览模式约每 2 秒输出一行 `[status]`，展示 FPS、`cap/cv/gap` 与 `frame_p95`、`enqueue-late-p95`、`send-late-p95`、`skip-held`、`expired`、`log-dropped`；开启随机偏移时末尾附带 `offset:均值[最小..最大](n=采样数)`（仅统计真实采样的点击与长押头）。
- 每行末尾 `t_ms` 共用同一 `perf_counter` 起点；触摸日志附带 `due_ms`、`target_lane`、`pointer` 与 Android 坐标 `x/y`。

### 常见问题

- **手动输入有效、程序无效**：确认开启 `--send-keys`。传统捕获或键盘输入需要 MuMu 在前台。触摸模式请先用 `adb_gbp_touch` 独立测试确认 ADB 与 `scrcpy-server` 连通。
- **漏键或判定偏移**：先关闭随机偏移，检查 `[status]` 中的 `send-late-p95`、`skip-held`、`expired` 及 `[geometry]` 中的换算参数；排查漏判建议导出 `Ctrl+Shift+F12` 日志或使用 `devtools` 录屏离线回放。
- **性能瓶颈**：关闭 `--preview`；可调整 `--cv-threads`（默认 2，小区域并非越大越快）或降低 `--process-width`（过低会影响远处小音符识别）。

## 离线工具

### 独立采集、回放与测评（`devtools`）

`devtools/` 提供独立的录制、回放、算法对比与回归检查工具，数据默认输出到已忽略的 `devtools/data/` 与 `devtools/runs/`，详细用法见 [devtools/README.md](devtools/README.md)：

```powershell
uv run python -m devtools.capture --seconds 120 --output devtools/data/song01
uv run python -m devtools.replay devtools/data/song01 --output devtools/runs/baseline01
uv run python -m unittest devtools.checks
```

### 单张/目录截图离线分析

```powershell
uv run python -m auto_gbp.detect_notes path/to/screenshots --output output
```

主要输出 `04_overlay.png`（候选框与判定线）、`06_relevant_only.png`（过滤像素）、`08_features.png`（纯色特征）、`09_judgment_mask.png` 与 `notes.json`。

## 项目结构与开发

```text
auto-gbp/
├── auto_gbp/                  # 主项目 Python 包
│   ├── live_preview.py        # 窗口捕捉、参数解析、主循环、预览与热键
│   ├── detect_notes.py        # OpenCV 颜色分割、音符/双押拆分、绿条轨迹与离线分析
│   ├── geometry.py            # 16:9 透视投影与 MuMu 顶栏纵横向统一补偿
│   ├── tap_output.py          # 跨帧指数曲线跟踪、长押状态机、键盘调度与正态偏移
│   ├── touch_output.py        # 多点触摸滑条控制器与手势调度器（含 flick 驻留/错峰）
│   ├── region_capture.py      # Windows 合并裁剪区高效抓屏
│   ├── judgment_monitor.py    # 判定文字模板匹配监测线程
│   ├── judgment_templates/    # 内置 MISS / PERFECT / GREAT 模板
│   ├── runtime_log.py         # 有界异步日志与 Ctrl+Shift+F12 导出
│   ├── launcher.py            # TOML 配置读写、校验与 plain 菜单
│   └── launcher_tui.py        # Textual 终端设置界面
├── devtools/                  # 独立录制、离线回放、测评与回归检查
├── adb_gbp_touch/             # ADB 多点触摸 Git 子模块
├── config.example.toml        # 配置示例
├── pyproject.toml             # 项目依赖
└── README.md
```

- **升级子模块**：先在 `adb_gbp_touch` 仓库提交并推送，再在主仓库 `git add adb_gbp_touch` 提交新指针；显式拉取上游更新使用 `git submodule update --remote adb_gbp_touch`。
- **本地文件忽略**：`tests/`、`config.toml`、`tools/`、`debug/`、`output/`、`test_pic/`、`devtools/data/`、`devtools/data_backup/`、`devtools/runs/` 与 `*.log` 均已通过 `.gitignore` 排除。本地已有 `tests/` 时可运行 `uv run python -m unittest discover -s tests`。

## 已知限制

这是依赖固定布局和人工延迟的原型。背景特效、严重掉帧、极高密度同轨音符、复杂交叉长押和变速谱面仍可能导致误判。请仅在允许的环境下使用。
