# 独立采集、回放与测评

从**项目根目录**运行，使用现有 Python 依赖。所有开发工具位于 `devtools`，数据默认放在已忽略的 `devtools/data`、`devtools/runs`。不修改启动器或游戏主循环，不连接 ADB、不发送键盘或触摸。

## 1. 采集

先打开游戏。传统捕获需要模拟器窗口可见且未被遮挡。MuMu SDK 可以后台采集，使用配置中的截图方式或在命令后追加 `-- --capture-backend mumu --mumu-instance 0`。读取项目 `config.toml`（存在时），也可用 `--config` 指定配置。即使配置中 `send_keys=true`，工具也会强制禁用真实输入、随机偏移和判定监测。

```powershell
uv run python -m devtools.capture --list
uv run python -m devtools.capture --seconds 120 --output devtools/data/song01
```

默认倒计时 3 秒，采集 120 秒；Ctrl+C 提前正常结束并等待队列写完。目录须不存在。可在 `--` 后覆盖主程序参数，例如：

```powershell
uv run python -m devtools.capture --seconds 30 --output devtools/data/clip01 -- --title "MuMu安卓设备" --process-width 1200 --top-band 34 260
```

有多个同名窗口时使用 `-- --hwnd 0x123456`。客户区包含工具栏/黑边时使用 `-- --crop X Y W H`；裁剪须对应完整游戏画面。

采集器复用主程序的区域捕捉和缩放逻辑。top/bottom 只捕捉对应识别区，PNG 仍保留完整画面坐标大小，区外为黑色；full 模式保存缩放后的全图。PNG 为**实际检测输入的无损图**，不是原生分辨率录像；若需更高分辨率训练素材，采集时增大 `--process-width`。

录制目录：

```text
session.json          # 配置、时间基准、Git版本/是否有未提交修改、帧数、丢帧数
frames.jsonl          # 每帧编号、采集时间 t_ms、尺寸、连续段 segment、PNG路径
frames/00000000.png   # 无损BGR画面
```

时间戳在屏幕复制完成后获取，以本次采集启动为零点。写盘使用有界后台队列，写盘来不及时丢帧并保留编号、时间缺口。`--queue-size` 默认 32。控制台每两秒输出保存和丢帧数量。传统捕获在最小化时跳过采集，恢复或尺寸变化后开始新连续段。SDK 模式下持续保存读取到的帧，可能有重复帧，分辨率变化后需重启采集。`complete=false` 表示异常中断，仍可回放已完整写入的前缀。

采集是独立进程，画面不保证与另一个正在运行的主程序逐帧相同。为模型收集样本时可只开采集器，在游戏中使用回放/自动演示。当前没有最近几秒的环形缓存或全局快捷键。

## 2. 回放

```powershell
uv run python -m devtools.replay devtools/data/song01 --output devtools/runs/baseline01
uv run python -m devtools.replay devtools/data/song01 --output devtools/runs/view01 --preview --speed 0.5
```

无预览时尽快处理；预览支持空格暂停/继续、N 单步、Q 退出。预览显示检测框、帧编号、录制时间及本帧动作。Q 提前结束的回放标记为未完成，不能直接测评。

回放直接调用 `analyze_top_frame/analyze_frame`、`CrossingTracker`、当前长按控制器。所有跨线、消失确认、角色确认和关联都由**录制时间**驱动；机器回放快慢不改变结果。连续段变化、画面尺寸变化、帧间隔超过默认 250ms 时重建跟踪，并在摘要中记录被中断的长按；可用 `--gap-reset-ms` 调整阈值。不要把这些中断当成已正确释放。

可在 `--` 后改变观察线、间距、识别开关、延迟等，比较参数效果。已采集的 `region/process_width/crop/top_band/lower_band` 不能修改，避免将未采集到的黑色像素当成新区域。

输出文件：

| 文件 | 内容 |
| --- | --- |
| `detections.jsonl` | 每帧候选、角色、绿条位置、跟踪和活动长按状态 |
| `events.jsonl` | tap、hold-down/move/up、handoff-up、flick、tail-flick 决策 |
| `summary.json` | 动作数、跟踪重置、末尾未结束长按、检测/控制耗时中位数和P95 |
| `annotations.template.json` | 空白人工标注表，默认 `reviewed=false` |

事件 `time_ms` 是算法给出的观察线跨越/控制边界时刻；长按普通尾可已包含控制器的尾缓冲。`observed_ms` 是产生决策的那帧采集时间，`requested_due_ms` 是叠加基础或 Flick 延迟后的请求时间。token 包含回放连续段前缀，避免重置后编号复用。

**第一版测到控制器决策层为止。** 不启动生产调度线程，不模拟调度器的尾偏移限制、队列取消、最长长按 watchdog、键盘冲突、触摸报文或游戏接收；因此 requested_due_ms 不等于最终调度执行时间。检测/控制耗时也不含采集、PNG解码、JSON写盘和 Android 处理，不能当实时整链路FPS。当前算法本身的漏检/关联问题会原样保留，工具不修复它们。

## 3. 人工标注与测评

复制 `annotations.template.json` 为录制目录里的 `annotations.json`，观看相关片段后填写。**不要把算法输出直接当作正确答案。** `start_ms/end_ms` 是你已完整检查的时间区间，区间内所选 `actions` 的所有真实事件都需标出，否则未标出的预测会被计为误报；区间外和未选择动作不计分。首尾建议留出完整观察上下文。

```json
{
  "schema_version": 1,
  "recording": "D:/CodePy/auto-gbp/devtools/data/song01",
  "reviewed": true,
  "time_basis": "time_ms",
  "start_ms": 1000,
  "end_ms": 5000,
  "actions": ["tap", "hold-down", "hold-up", "flick", "tail-flick"],
  "events": [
    {"id": "tap01", "action": "tap", "lane": 2, "time_ms": 1200},
    {"id": "holdA-head", "action": "hold-down", "lane": 3, "time_ms": 2000, "hold_id": "A"},
    {"id": "holdA-tail", "action": "tail-flick", "lane": 4, "time_ms": 3500, "hold_id": "A"}
  ]
}
```

轨道从 0 到 6，允许小数。时间对应录制观察线上的理想跨线/动作边界，**不填叠加345ms后的触摸时间，也不能直接填未同步的谱面秒数**。普通长按尾若按几何越线标注，会把现有尾缓冲表现为时间偏差；也可约定标注目标包含缓冲，但同批比较必须采用同一规范。第一版是手工JSON事件标注，尚无鼠标标注界面、逐帧检测框/分割像素评分。

`hold_id` 为人工定义的一条长按身份，相同长按的起点、终点或尾 Flick 填同一值，用于发现两条串成一条，或一条被拆成多条。只能检查成功匹配且有 hold_id 的事件；缺少起手/终点标注时，身份检查覆盖会不足。键盘换轨的代际token按同一长按合并。

```powershell
uv run python -m devtools.evaluate devtools/runs/baseline01 devtools/data/song01/annotations.json --output devtools/runs/baseline01/report.json
```

报告包含漏事件、多余事件、precision/recall/F1、匹配事件的有符号时间误差中位数/绝对误差P95，以及身份拆分/合并明细。默认同类型、轨道差不超过0.35、时间差不超过30ms；可用 `--lane-tolerance/--tolerance-ms` 调整。采用最大数量的一对一匹配，优先搜索时间近的候选；不保证全局总时间误差最小，密集音符的匹配仍需人工检查。空分母指标记 null；只有人工确认的空白区间才可用于统计纯误报。

## 4. 接入模型

未来的模型适配器实现以下函数，返回结构与当前检测器相同，预览图字典可为空：

```python
def detect(image, args, render=False):
    # image: 已录制的BGR完整坐标画布；args: 已解析的有效运行设置
    # result: blue_notes/yellow_notes/green_nodes/flick_notes 等现有字段
    # yellow_notes需提供hold_connected；长按模式还需green_positions/green_ribbon
    # 节点坐标必须是输入画布坐标，不是模型缩放图或局部ROI坐标
    return result, {}
```

```powershell
uv run python -m devtools.replay devtools/data/song01 --output devtools/runs/model01 --detector your_package.adapter:detect
uv run python -m devtools.evaluate devtools/runs/model01 devtools/data/song01/annotations.json --output devtools/runs/model01/report.json
```

用同一份录制和人工标注比较基线与模型。每次回放运行当前工作区代码，录制的 Git 版本只供追溯，未提交代码不会自动归档。模型加载/热身和推理耗时应自行区分；内置耗时统计不自动移除首帧。

## 开发验证

```powershell
uv run python -m unittest devtools.checks -v
```

验证包括无损保存、录制时间插值、启动线下保护、长按头尾身份、连续段/长间隔重置、重复回放一致性、写盘失败、测评匹配和标注约束。均使用临时合成数据，不启动模拟器或发送输入。游戏中的最终准确率和真实采集性能需要另行实测。
