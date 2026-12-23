"""Capture Windows gameplay, optionally preview, and schedule opt-in tap output."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, nullcontext
from collections import deque
import ctypes
from ctypes import wintypes
import sys
import time

import cv2
import mss
import numpy as np

from .detect_notes import analyze_frame, analyze_top_frame, detect_bottom_blue, draw_bottom_keys
from .geometry import LaneGeometry, frame_geometry
from .tap_output import (CrossingTracker, TapScheduler, DelayEstimator, Keyboard,
                         GreenHoldController, SlidingHoldController, lane_projection)


class GlobalHotkeys:
    """Register function keys on the capture thread without a preview window."""
    ACTIONS = {1: -50, 2: 50, 3: -10, 4: 10, 5: "pause", 6: "exit", 7: "export-keys"}

    def __init__(self, user):
        self.user, self.registered = user, []
        user.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                     wintypes.UINT, wintypes.UINT, wintypes.UINT]
        try:
            for hotkey_id in self.ACTIONS:
                # F6..F11; MOD_NOREPEAT prevents held keys making large jumps.
                modifiers = 0x4006 if hotkey_id == 7 else 0x4000
                label = 'Ctrl+Shift+F12' if hotkey_id == 7 else f'F{hotkey_id + 5}'
                if not user.RegisterHotKey(None, hotkey_id, modifiers, 0x74 + hotkey_id):
                    raise RuntimeError(f"{label} 快捷键被占用；可加 --no-hotkeys 禁用全局快捷键")
                self.registered.append(hotkey_id)
        except Exception:
            self.close()
            raise

    def poll(self):
        message = wintypes.MSG()
        actions = []
        while self.user.PeekMessageW(ctypes.byref(message), None, 0x0312, 0x0312, 1):
            action = self.ACTIONS.get(message.wParam)
            if action is not None:
                actions.append(action)
        return actions

    def close(self):
        for hotkey_id in self.registered:
            self.user.UnregisterHotKey(None, hotkey_id)
        self.registered.clear()


def windows_api():
    if sys.platform != "win32":
        raise RuntimeError("实时窗口捕捉目前只支持 Windows")
    user = ctypes.WinDLL("user32", use_last_error=True)
    # Physical pixels, including systems with Windows display scaling enabled.
    try:
        user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except AttributeError:
        user.SetProcessDPIAware()
    user.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user.IsWindow.argtypes = [wintypes.HWND]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.IsIconic.argtypes = [wintypes.HWND]
    user.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    return user


def list_windows(user):
    items = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def callback(hwnd, _):
        if user.IsWindowVisible(hwnd):
            length = user.GetWindowTextLengthW(hwnd)
            title = ctypes.create_unicode_buffer(length + 1)
            user.GetWindowTextW(hwnd, title, length + 1)
            if title.value:
                items.append((int(hwnd), title.value))
        return True

    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.EnumWindows(callback, 0)
    return items


def capture_region(user, hwnd, crop):
    if not user.IsWindow(hwnd):
        raise RuntimeError("目标窗口已关闭")
    if user.IsIconic(hwnd):
        return None
    rect = wintypes.RECT()
    origin = wintypes.POINT(0, 0)
    if not user.GetClientRect(hwnd, ctypes.byref(rect)) or not user.ClientToScreen(hwnd, ctypes.byref(origin)):
        raise RuntimeError("无法取得目标窗口客户区")
    width, height = rect.right, rect.bottom
    x, y, w, h = crop if crop else (0, 0, width, height)
    if min(x, y) < 0 or min(w, h) <= 0 or x + w > width or y + h > height:
        raise RuntimeError(f"裁剪区域超出客户区 {width}x{height}，请重新设置 --crop")
    return {"left": origin.x + x, "top": origin.y + y, "width": w, "height": h}


class FramePacer:
    """Keep a continuous deadline instead of adding oversleep to every frame."""
    def __init__(self, fps):
        self.period = 1 / fps
        self.deadline = None

    def remaining(self, now):
        if self.deadline is None:
            self.deadline = now
        elif now - self.deadline > 4 * self.period:
            self.deadline = now - self.period
        self.deadline += self.period
        return max(0., self.deadline - now)


class FrameTiming:
    """Rolling elapsed-time rate; report long intervals instead of averaging 1/dt."""
    def __init__(self):
        self.samples = deque()
        self.stages = deque()
        self.last_ended = None

    def add(self, captured, start=None, ended=None):
        self.samples.append(captured)
        cap = 0. if start is None else (captured - start) * 1000
        processing = 0. if ended is None else (ended - captured) * 1000
        gap = 0. if start is None or self.last_ended is None else (start - self.last_ended) * 1000
        self.stages.append((cap, processing, gap))
        self.last_ended = ended
        while len(self.samples) > 2 and captured - self.samples[0] > 2:
            self.samples.popleft()
            self.stages.popleft()

    def stage_summary(self):
        if not self.stages:
            return ''
        cap, processing, gap = np.percentile(self.stages, 95, axis=0)
        return f'cap_p95:{cap:.1f}ms cv_p95:{processing:.1f}ms gap_p95:{gap:.1f}ms'

    def summary(self):
        if len(self.samples) < 2:
            return 0., 0.
        elapsed = self.samples[-1] - self.samples[0]
        rate = (len(self.samples) - 1) / max(elapsed, 1e-6)
        intervals = np.diff(self.samples) * 1000
        return rate, float(np.percentile(intervals, 95))


class BandCanvas:
    """Owned by one capture loop. Its image is valid until the next grab."""
    def __init__(self):
        self.layout = None

    def resize_into(self, pixels, width, height, left, top, right, bottom):
        layout = width, height, left, top, right, bottom
        if layout != self.layout:
            self.frame = np.zeros((height, width, 3), np.uint8)
            self.band = self.frame[top:bottom, left:right]
            self.layout = layout
        cv2.resize(pixels, (right - left, bottom - top), dst=self.band, interpolation=cv2.INTER_AREA)
        return self.frame


def capture_top_only(capture, region, process_width, band, monitor=None, canvas=None):
    """Grab only the central top band, retaining full-game coordinate geometry."""
    width, height = region["width"], region["height"]
    sx, sy = width / 1600, height / 900
    half = 40 + 1.03 * band[1]
    x1, x2 = max(0, round((800 - half) * sx)), min(width, round((800 + half) * sx) + 1)
    y1, y2 = round(band[0] * sy), min(height, round(band[1] * sy) + 1)
    # A single screen read supplies both consumers. Keep the original note crop
    # and resize geometry, even when the captured rectangle extends below it.
    bounds = monitor.capture_bounds(width, height) if monitor else None
    gx1, gy1, gx2, gy2 = x1, y1, x2, y2
    if bounds:
        jx1, jy1, jx2, jy2 = bounds
        gx1, gy1 = min(x1, jx1), min(y1, jy1)
        gx2, gy2 = max(x2, jx2), max(y2, jy2)
    if hasattr(capture, 'grab_regions'):
        regions = [dict(left=region['left']+x1, top=region['top']+y1,
                        width=x2-x1, height=y2-y1)]
        if bounds:
            regions.append(dict(left=region['left']+jx1, top=region['top']+jy1,
                                width=jx2-jx1, height=jy2-jy1))
        blocks = capture.grab_regions(regions)
        captured = time.perf_counter()
        pixels = blocks[0]
        if bounds and monitor.wants_frame(captured):
            monitor.submit(blocks[1], captured)
    else:
        small_region = {"left": region["left"] + gx1, "top": region["top"] + gy1,
                        "width": gx2 - gx1, "height": gy2 - gy1}
        grabbed = np.asarray(capture.grab(small_region))
        captured = time.perf_counter()
        pixels = cv2.cvtColor(grabbed[y1-gy1:y2-gy1, x1-gx1:x2-gx1], cv2.COLOR_BGRA2BGR)
        if bounds and monitor.wants_frame(captured):
            monitor.submit(cv2.cvtColor(grabbed[jy1-gy1:jy2-gy1, jx1-gx1:jx2-gx1], cv2.COLOR_BGRA2BGR), captured)
    ratio = min(1, process_width / width)
    out_width, out_height = round(width * ratio), round(height * ratio)
    left, right = round(x1 * ratio), min(out_width, round(x2 * ratio))
    top, bottom = round(y1 * ratio), min(out_height, round(y2 * ratio))
    if right <= left or bottom <= top:
        raise RuntimeError("捕捉区域过小，请增大 process-width 或顶部范围")
    frame = (canvas or BandCanvas()).resize_into(pixels, out_width, out_height, left, top, right, bottom)
    return frame, captured


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-backend', choices=('keyboard', 'touch'), default='keyboard', help='touch 使用持续触点完成点击、滑条和 flick；send-keys 同时控制真实触摸')
    parser.add_argument('--touch-flick-duration-ms', type=float, default=40, help='触摸 flick 滑动持续时间，默认 40ms')
    parser.add_argument('--touch-flick-distance', type=float, default=120, help='触摸 flick 向上距离，900 高基准，默认 120')
    parser.add_argument('--touch-flick-delay-ms', type=float, default=None, help='触摸 flick 独立延迟；留空跟随 touch-delay-ms')
    parser.add_argument('--adb-path', default='adb', help='ADB 可执行文件路径')
    parser.add_argument('--adb-serial', default='127.0.0.1:5555', help='本地模拟器 ADB 地址，请确认实例')
    parser.add_argument('--touch-server', default='tools/scrcpy-win64-v3.3.3/scrcpy-server', help='scrcpy 3.3.3 Android 服务端，非 exe')
    parser.add_argument('--touch-size', nargs=2, type=int, default=(1920, 1080), help='当前横屏 Android 分辨率，非窗口尺寸')
    parser.add_argument('--touch-delay-ms', type=float, default=0, help='触摸后端独立延迟（覆盖 top/bottom 延迟），默认 0 待校准')
    parser.add_argument("--list", action="store_true", help="列出可见窗口及 HWND")
    parser.add_argument('--capture-backend', choices=('screen', 'mumu'), default='screen',
                        help='传统捕获要求窗口可见。MuMu SDK 直接读取安卓画面，触摸模式允许后台输入。')
    parser.add_argument('--mumu-path', help='MuMu 安装根目录，留空从 Windows 注册表自动查找')
    parser.add_argument('--mumu-instance', type=int, default=0, help='MuMu 多开器实例编号，主实例通常为 0，和 ADB 端口不同')
    parser.add_argument('--mumu-display', type=int, default=0, help='安卓显示器编号，默认 0。scrcpy 触摸只支持主屏。')
    select = parser.add_mutually_exclusive_group()
    select.add_argument("--title", default="MuMu", help="目标窗口标题子串，默认 MuMu（大小写不敏感）")
    select.add_argument("--hwnd", type=lambda value: int(value, 0), help="窗口句柄，支持十六进制")
    parser.add_argument("--crop", nargs=4, type=int, metavar=("X", "Y", "W", "H"),
                        help="客户区内游戏画面的物理像素矩形，排除工具栏及黑边")
    parser.add_argument("--fps", type=float, default=60, help="采集频率上限，默认 60")
    parser.add_argument("--process-width", type=int, default=800,
                        help="识别宽度上限，默认 800；坐标基于缩小后的图像")
    parser.add_argument("--cv-threads", type=int, default=2, help="OpenCV 线程数，默认 2")
    parser.add_argument("--preview-width", type=int, default=1280)
    preview = parser.add_mutually_exclusive_group()
    preview.add_argument("--preview", dest="no_preview", action="store_false", help="开启捕捉预览及底部测量；默认关闭")
    preview.add_argument("--no-preview", dest="no_preview", action="store_true", help="关闭预览及底部测量（默认，兼容旧命令）")
    parser.set_defaults(no_preview=True)
    parser.add_argument("--no-hotkeys", action="store_true", help="不注册全局 F6～F11 和 Ctrl+Shift+F12 快捷键")
    parser.add_argument("--region", choices=("top", "bottom", "full"), default="top", help="识别模式：top 顶部 / bottom 底部 / full 全图")
    parser.add_argument("--lower-band", nargs=2, type=float, default=(480, 700), metavar=("Y1", "Y2"),
                        help="bottom 模式识别范围，900 高基准；不同于 bottom-band 延迟测量区")
    parser.add_argument("--lower-observation-y", type=float, default=600, help="bottom 模式观察线，默认 600")
    parser.add_argument("--bottom-delay-ms", type=float, default=0,
                        help="bottom 模式独立延迟，默认 0 仅供校准，不沿用顶部 delay-ms")
    parser.add_argument("--bottom-flick-delay-ms", type=float, default=None,
                        help="bottom 模式 flick 延迟，留空沿用 bottom-delay-ms")
    parser.add_argument("--top-band", nargs=2, type=float, default=(80, 240), metavar=("Y1", "Y2"),
                        help="顶部检测范围，默认 80 到 240（900 高基准）")
    parser.add_argument("--observation-y", type=float, default=160, help="顶部虚拟观察线，900 高基准")
    parser.add_argument("--confirmation-y", type=float, default=None,
                        help="顶部确认线，自动值 200，设为 0 使用单线。延迟仍从第一条线计算")
    parser.add_argument("--judgment-y", type=float, default=738.52, help="固定底部判定线，900 高基准")
    parser.add_argument("--send-keys", action="store_true", help="启用真实按键；默认仅输出日志")
    parser.add_argument("--key-log", action="store_true", help="打印成功发送的按下/释放日志，默认关闭")
    parser.add_argument('--judgment-monitor', action=argparse.BooleanOptionalAction, default=False,
                        help='独立线程监测下方判定字样，随 key 日志导出；内置 MISS/PERFECT/GREAT 模板')
    parser.add_argument('--judgment-roi', nargs=4, type=int, default=(640, 580, 320, 110),
                        metavar=('X', 'Y', 'W', 'H'), help='判定文字区域，1600x900 游戏画面基准')
    parser.add_argument('--judgment-fps', type=float, default=60, help='判定线程采样上限，默认 60')
    parser.add_argument('--judgment-threshold', type=float, default=.65, help='判定模板匹配阈值，默认 0.65')
    parser.add_argument('--judgment-templates', default=None, help='可选判定模板目录，替代内置模板')
    parser.add_argument("--input-mode", choices=("scan", "vk"), default="vk",
                        help="键盘输入方式，默认 vk（附带有效扫描码）；scan 用于对照")
    parser.add_argument("--test-key", choices=list("asdfjklqweruio"),
                        help="仅测试指定按键，不捕捉、不识别；需显式 send-keys")
    parser.add_argument("--delay-ms", type=float, default=350, help="从顶部观察线到按键的人工延迟，默认 350ms；需按游戏速度校准")
    parser.add_argument("--hold-ms", type=float, default=30, help="普通音符按键持续时间，默认 30ms")
    parser.add_argument("--flicks", action=argparse.BooleanOptionalAction, default=True,
                        help="粉色 flick 的 qweruio 手势宏处理，默认开启；--no-flicks 关闭")
    parser.add_argument("--flick-delay-ms", type=float, default=None,
                        help="flick 初始延迟，默认沿用 delay-ms；热键同步调整两种延迟")
    parser.add_argument("--flick-hold-ms", type=float, default=30, help="手势宏按键持续时间，默认 30ms")
    parser.add_argument("--flick-tail-release-ms", type=float, default=30,
                        help="长押尾 flick 宏触发后释放长押的间隔，默认 30ms")
    parser.add_argument("--flick-tail-guard-ms", type=float, default=250,
                        help="尾 flick 候选保护期，默认 250ms；不是宏触发延迟，范围 [0,2000]")
    parser.add_argument("--timing-jitter", action="store_true", help="启用截断在 [-83,+100]ms 的正态时间偏移")
    parser.add_argument("--jitter-mean-ms", type=float, default=5, help="正态偏移均值 μ，默认 +5ms")
    parser.add_argument("--jitter-sigma-ms", type=float, default=21.5, help="正态偏移标准差 σ，默认 21.5ms；0 为固定偏移")
    parser.add_argument("--jitter-seed", type=int, default=None, help="随机偏移种子，用于复现调试")
    parser.add_argument("--green-holds", action=argparse.BooleanOptionalAction, default=True,
                        help="绿色长押处理，默认开启；关闭时同时禁用换轨")
    parser.add_argument("--green-slides", action=argparse.BooleanOptionalAction, default=True,
                        help="实验性相邻变轨双键保持，默认开启；--no-green-slides 切回同轨长押")
    parser.add_argument("--slide-overlap-ms", type=float, default=30, help="换轨新旧键重叠时间，默认 30ms")
    parser.add_argument("--green-gap-ms", type=float, default=60, help="绿色连接带消失确认时间，默认 60ms")
    parser.add_argument("--green-tail-release-ms", type=float, default=0,
                        help="普通长押尾额外释放缓冲，默认 0ms，范围 [0,200]；不影响 flick 尾")
    parser.add_argument("--max-hold-ms", type=float, default=15000, help="长押强制释放保护，默认 15000ms")
    parser.add_argument("--lane-spacing", type=float, default=43,
                        help="观察线轨距，1600 宽基准；默认 43，MuMu 顶栏窗口自动校正，手动改值后使用指定轨距")
    parser.add_argument("--bottom-band", nargs=2, type=float, default=(650, 775), metavar=("Y1", "Y2"))
    parser.add_argument("--bottom-offset", type=float, default=24,
                        help="底部检测线在实际判定线上方的距离，900 高基准；用末端速度外推剩余时间")
    parser.add_argument("--measure-tolerance-ms", type=float, default=250,
                        help="同轨延迟匹配相对人工 delay 的容差，默认 +/-250ms")
    parser.add_argument("--key-x", nargs=7, type=float, default=(243, 434, 619, 800, 983, 1169, 1353),
                        help="底部七个键标记的 x，1600 宽基准")
    return parser


def parse_args(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not all(0 <= value <= 2147483647 for value in (args.mumu_instance, args.mumu_display)):
        parser.error('MuMu 实例和显示器编号须为非负 32 位整数')
    if args.capture_backend == 'mumu' and args.send_keys and args.output_backend == 'touch' and args.mumu_display:
        parser.error('当前触摸通道只能控制主屏，请使用 --mumu-display 0 或关闭真实输入')
    x, y, w, h = args.judgment_roi
    if min(x, y) < 0 or min(w, h) < 20 or x + w > 1600 or y + h > 900:
        parser.error('judgment-roi 需位于 1600x900 内，宽高至少 20')
    if not 1 <= args.judgment_fps <= 120 or not 0 < args.judgment_threshold <= 1:
        parser.error('judgment-fps 需在 1..120，judgment-threshold 需在 (0,1]')
    import math
    for value in vars(args).values():
        values = value if isinstance(value, (list, tuple)) else [value]
        if any(isinstance(item, float) and not math.isfinite(item) for item in values):
            parser.error("数值参数必须是有限数值")
    if args.touch_delay_ms < 0 or not all(10 <= value <= 65535 for value in args.touch_size):
        parser.error('touch-delay-ms 必须非负，touch-size 必须在 10..65535')
    if not 10 <= args.touch_flick_duration_ms <= 100 or not 1 <= args.touch_flick_distance <= 300:
        parser.error('touch-flick-duration-ms 需在 10..100，touch-flick-distance 需在 1..300')
    if args.touch_flick_delay_ms is not None and args.touch_flick_delay_ms < 0:
        parser.error('touch-flick-delay-ms 必须非负')
    if args.output_backend == 'touch':
        host, _, port = args.adb_serial.rpartition(':')
        if host not in ('localhost', '127.0.0.1') or not port.isdigit() or not 1 <= int(port) <= 65535:
            parser.error('触摸模式 adb-serial 必须是本地地址及有效端口')
        if args.test_key:
            parser.error('触摸模式不支持 test-key，请使用 touch_probe.py')
    if not 0 <= args.flick_tail_guard_ms <= 2000:
        parser.error("flick-tail-guard-ms 必须位于 [0,2000] 内")
    if not (0 <= args.lower_band[0] < args.lower_observation_y < args.lower_band[1] <= 900
            and args.lower_observation_y < args.judgment_y):
        parser.error("需满足 0 <= lower-band Y1 < lower-observation-y < Y2 <= 900，观察线须在判定线上方")
    if args.bottom_delay_ms < 0 or (args.bottom_flick_delay_ms is not None and args.bottom_flick_delay_ms < 0):
        parser.error("bottom-delay-ms 和 bottom-flick-delay-ms 必须非负")
    if not args.green_holds:
        args.green_slides = False
    if not 0 < args.flick_tail_release_ms <= 200:
        parser.error("flick-tail-release-ms 必须位于 (0,200] 内")
    if args.test_key and not args.send_keys:
        parser.error("test-key 会发送真实按键，请同时指定 --send-keys")
    if args.fps <= 0 or min(args.preview_width, args.process_width, args.cv_threads) <= 0:
        parser.error("fps、宽度和线程数必须大于 0")
    if args.delay_ms < 0 or args.hold_ms <= 0 or args.lane_spacing <= 0:
        parser.error("delay-ms 必须非负，hold-ms 和 lane-spacing 必须大于 0")
    if args.flick_hold_ms <= 0 or (args.flick_delay_ms is not None and args.flick_delay_ms < 0):
        parser.error("flick-hold-ms 必须为正，flick-delay-ms 必须非负")
    if not 0 < args.slide_overlap_ms <= 200:
        parser.error("slide-overlap-ms 必须位于 (0,200] 内")
    if not 0 < args.green_gap_ms < args.max_hold_ms:
        parser.error("需满足 0 < green-gap-ms < max-hold-ms")
    if not 0 <= args.green_tail_release_ms <= 200:
        parser.error("green-tail-release-ms 必须位于 [0,200] 内")
    bottom_y = args.judgment_y - args.bottom_offset
    if not (0 <= args.bottom_band[0] < bottom_y < args.bottom_band[1] <= 900
            and args.bottom_offset >= 0 and args.measure_tolerance_ms > 0
            and all(0 <= x < 1600 for x in args.key_x)
            and all(a < b for a, b in zip(args.key_x, args.key_x[1:]))):
        parser.error("底部检测线必须在 bottom-band 内，offset 非负、容差正数、key-x 递增且位于 [0,1600)")
    if not (0 <= args.top_band[0] <= args.observation_y < args.top_band[1] <= 900
            and 0 <= args.judgment_y < 900):
        parser.error("需满足 0 <= Y1 <= observation-y < Y2 <= 900，且 judgment-y 位于 [0,900)")
    if args.confirmation_y is None:
        args.confirmation_y = 200 if args.observation_y == 160 and args.top_band[1] > 200 else 0
    if args.confirmation_y and not args.observation_y < args.confirmation_y < args.top_band[1]:
        parser.error("确认线需满足 observation-y < confirmation-y < 顶部下界，或设为 0 关闭")
    return args, parser


def hold_offset_bounds(action, token):
    """Conservative windows relative to calibrated arrival, in milliseconds.

    Initial heads retain tap jitter. Migration presses and paired handoffs use
    the same clamp, preserving overlap. Ordinary tails already include the
    controller's release buffer; flick tails have their own atomic schedule.
    """
    if action == 'hold-up':
        return (0, 20)
    if action == 'handoff-up' or (action == 'hold-down' and ':' in str(token)
                                and str(token).split(':')[1] != '0'):
        return (20, 60)
    return None


def runtime_settings(args):
    """Resolve a copy, preserving separately saved top/bottom calibration."""
    resolved = argparse.Namespace(**vars(args))
    if args.region == "bottom":
        resolved.top_band = args.lower_band
        resolved.observation_y = args.lower_observation_y
        resolved.lane_spacing = ((args.key_x[-1] - args.key_x[0]) / 6
                                 * (5 + .36 * args.lower_observation_y)
                                 / (5 + .36 * args.judgment_y))
        resolved.delay_ms = args.bottom_delay_ms
        resolved.flick_delay_ms = args.bottom_flick_delay_ms
    if args.output_backend == 'touch':
        resolved.delay_ms = args.touch_delay_ms
        resolved.flick_delay_ms = args.touch_flick_delay_ms
    # Keep flicks and connected holds at the same depth, including short delays.
    delay = resolved.delay_ms
    if args.flicks and resolved.flick_delay_ms is not None:
        delay = min(delay, resolved.flick_delay_ms)
    if args.region != 'top' or delay < 120:
        resolved.confirmation_y = 0
    return resolved


def make_tracker(args, kind):
    distance = 55 * (5 + .36 * args.observation_y) / (5 + .36 * 160) if args.region == 'bottom' else 55
    delay = args.flick_delay_ms if kind == 'flick' and args.flick_delay_ms is not None else args.delay_ms
    return CrossingTracker(args.lane_spacing, match_distance=distance, confirmation_y=args.confirmation_y,
                           delay_ms=delay, predict_taps=kind in ('tap', 'flick'))


def main(argv=None):
    with ExitStack() as resources:
        return run_main(argv, resources)


def run_main(argv, resources):
    args, parser = parse_args(argv)
    args = runtime_settings(args)
    bottom_y = args.judgment_y - args.bottom_offset
    cv2.setNumThreads(args.cv_threads)
    user = windows_api()
    sdk_mode = args.capture_backend == 'mumu'
    needs_window = not sdk_mode or (args.send_keys and args.output_backend == 'keyboard')
    items = list_windows(user) if args.list or needs_window else []
    if args.list:
        for hwnd, title in items:
            print(f"0x{hwnd:X}  {title}")
        return
    hwnd = args.hwnd
    if needs_window and hwnd is None:
        if not args.title:
            parser.error("请使用 --title 或 --hwnd 指定窗口；--list 可查看窗口列表")
        matches = [(handle, title) for handle, title in items if args.title.casefold() in title.casefold()]
        if len(matches) != 1:
            parser.error(f"找到 {len(matches)} 个匹配窗口，请用 --list 查看并使用 --hwnd 精确选择")
        hwnd = matches[0][0]
    # Geometry depends on the selected window, even when matched by HWND or
    # a short substring rather than the full MuMu title.
    args.title = dict(items).get(hwnd, args.title)
    if args.test_key:
        keyboard = Keyboard(args.input_mode)
        print(f"单键测试 mode={args.input_mode} key={args.test_key} hold={args.hold_ms}ms；"
              "3 秒内切回 MuMu 游戏画面。", flush=True)
        time.sleep(3)
        if not keyboard.focused(hwnd):
            raise RuntimeError("目标 MuMu 不在前台，取消单键测试")
        pressed = False
        try:
            keyboard.send(args.test_key)
            pressed = True
            print(f"[test-down] key={args.test_key} mode={args.input_mode}", flush=True)
            time.sleep(args.hold_ms / 1000)
        finally:
            if pressed:
                keyboard.send(args.test_key, up=True)
                print(f"[test-up] key={args.test_key} mode={args.input_mode}", flush=True)
        return
    sdk = None
    if sdk_mode:
        from .mumu_capture import MuMuCapture
        sdk = resources.enter_context(MuMuCapture(args.mumu_path, args.mumu_instance, args.mumu_display))
        print(f'MuMu SDK 实例 {args.mumu_instance}，显示器 {args.mumu_display}，{sdk.width}×{sdk.height}')
        if args.send_keys and args.output_backend == 'touch':
            if (sdk.width, sdk.height) != tuple(args.touch_size):
                raise RuntimeError('MuMu 截图尺寸与 touch-size 不一致，请检查实例及横屏分辨率')
            print(f'后台触摸已启用，ADB 目标 {args.adb_serial}，切换窗口不会暂停。')
    name = "Rhythm vision | 1-4 view | [ ] delay | SPACE pause | Q exit"
    if not args.no_preview:
        cv2.namedWindow(name, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(name, args.preview_width, round(args.preview_width * 9 / 16))
    mode = ord("1")
    frame_timing = FrameTiming()
    frame_pacer = FramePacer(args.fps)
    fps = 0.0
    tracker = make_tracker(args, 'tap')
    flick_tracker = make_tracker(args, 'flick')
    bottom_spacing = (args.key_x[-1] - args.key_x[0]) / 6 * (5 + .36 * bottom_y) / (5 + .36 * args.judgment_y)
    bottom_tracker = CrossingTracker(bottom_spacing, match_distance=180)
    estimator = DelayEstimator(args.delay_ms, args.measure_tolerance_ms)
    output_backend = None
    if args.output_backend == 'touch':
        print('触摸模式：滑条保持同一触点；flick 直接滑动。延迟独立，需重新校准。')
        if args.send_keys:
            from .touch_output import open_touch_output
            focus = sdk.fresh if sdk else Keyboard(args.input_mode).focused
            output_backend = resources.enter_context(open_touch_output(args, focus))
    scheduler_class, scheduler_options = TapScheduler, {}
    if args.output_backend == 'touch':
        from .touch_output import TouchScheduler
        scheduler_class = TouchScheduler
        scheduler_options = dict(flick_duration_ms=args.touch_flick_duration_ms,
                                 flick_distance=args.touch_flick_distance)
    scheduler = scheduler_class(hwnd, args.send_keys, args.hold_ms, key_log=args.key_log,
                             input_mode=args.input_mode, max_hold_ms=args.max_hold_ms,
                             flick_hold_ms=args.flick_hold_ms, timing_jitter=args.timing_jitter,
                             jitter_seed=args.jitter_seed, jitter_mean_ms=args.jitter_mean_ms,
                             jitter_sigma_ms=args.jitter_sigma_ms, output_backend=output_backend, **scheduler_options)
    resources.callback(scheduler.close)
    jitter_info = (f'on(mu={args.jitter_mean_ms:+g},sigma={args.jitter_sigma_ms:g}'
                   f'{"" if args.jitter_seed is None else f",seed={args.jitter_seed}"})'
                   if args.timing_jitter else 'off')
    scheduler.log(f'[session] wall_start={scheduler.log.wall_origin} clock=perf_counter '
                  f'backend={args.output_backend} capture={args.capture_backend} delay_ms={args.delay_ms:g} '
                  f'key_log={args.key_log} judgment_monitor={args.judgment_monitor} '
                  f'jitter={jitter_info}')
    judgment_monitor = None
    region_capture = None
    judgment_focus = None
    if args.judgment_monitor:
        if not sdk:
            judgment_focus = (scheduler.keyboard or Keyboard(args.input_mode)).focused
        if not sdk and args.no_preview and args.region in ('top', 'bottom'):
            from .region_capture import RegionCapture
            region_capture = resources.enter_context(RegionCapture())
        from .judgment_monitor import JudgmentDetector, JudgmentMonitor, TEMPLATE_DIR
        detector = JudgmentDetector(args.judgment_templates or TEMPLATE_DIR, args.judgment_threshold)
        judgment_monitor = JudgmentMonitor(scheduler.log, detector, args.judgment_roi, args.judgment_fps)
        resources.callback(judgment_monitor.close)
        scheduler.log(f'[judgment-monitor] started labels={",".join(sorted({label for label, _ in detector.templates}))} '
                      f'roi={args.judgment_roi} fps={args.judgment_fps:g} '
                      f'mode=visual-episodes timestamps=first-observed-not-game-judgment')
    if scheduler.jitter:
        print(f"正态偏移 μ={args.jitter_mean_ms:+g}ms σ={args.jitter_sigma_ms:g}ms；"
              f"普通点击/长押头理论 Perfect={scheduler.jitter.perfect_probability():.2%}（假设基础误差为零；flick 不偏移）")
    def new_green_controller():
        if args.green_slides:
            if args.output_backend == 'touch':
                from .touch_output import TouchSlideController
                controller = TouchSlideController(args.lane_spacing, args.green_gap_ms,
                                         tail_release_ms=args.green_tail_release_ms,
                                         flick_guard_ms=args.flick_tail_guard_ms)
            else:
                controller = SlidingHoldController(args.lane_spacing, args.green_gap_ms, args.slide_overlap_ms,
                                         tail_release_ms=args.green_tail_release_ms,
                                         flick_guard_ms=args.flick_tail_guard_ms)
        else:
            controller = GreenHoldController(args.lane_spacing, args.green_gap_ms,
                                   tail_release_ms=args.green_tail_release_ms,
                                   flick_guard_ms=args.flick_tail_guard_ms)
        controller.tracker = make_tracker(args, 'green')
        return controller

    continuous_touch = args.output_backend == 'touch' and args.green_slides
    green_controller = new_green_controller()
    paused = False
    delay_ms = args.delay_ms

    def reset_tracking():
        nonlocal green_controller, tracker, flick_tracker, bottom_tracker, estimator
        scheduler.cancel()
        green_controller = new_green_controller()
        tracker = make_tracker(args, 'tap')
        flick_tracker = make_tracker(args, 'flick')
        bottom_tracker = CrossingTracker(bottom_spacing, match_distance=180)
        estimator = DelayEstimator(delay_ms, args.measure_tolerance_ms)

    flick_offset_ms = 0 if args.flick_delay_ms is None else args.flick_delay_ms - args.delay_ms

    def change_delay(updated):
        nonlocal delay_ms, estimator
        scheduler.adjust_delay(updated - delay_ms)
        delay_ms = updated
        args.delay_ms = delay_ms
        args.flick_delay_ms = delay_ms + flick_offset_ms
        tracker.set_delay(delay_ms)
        green_controller.tracker.set_delay(delay_ms)
        flick_tracker.set_delay(args.flick_delay_ms)
        estimator = DelayEstimator(delay_ms, args.measure_tolerance_ms)

    last_report = time.perf_counter()
    hotkeys = None
    print("无预览模式：Ctrl+C 退出。" if args.no_preview else
          "预览已启动：1 特征图 / 2 标注图 / 3 过滤画面 / 4 原图；Q 或 Esc 退出。")
    if sdk:
        print("SDK 直接读取安卓画面，可遮挡窗口。模拟器需持续渲染，画面停滞时暂停输出。")
    else:
        print("这是屏幕区域捕捉：目标需保持可见且未被遮挡；最小化时暂停。")
    print(f"识别模式 {args.region}，观察线 {args.observation_y:g}，确认线 {args.confirmation_y:g} "
          f"(0 表示单线)，配置轨距 {args.lane_spacing:.2f}px")
    last_shape = None
    canvas = BandCanvas()
    if args.region == "bottom":
        print("底部模式使用独立 bottom-delay-ms；默认 0 未校准，请实验调整。")
    output = '后台触摸' if sdk and args.output_backend == 'touch' else '真实输入（仅目标窗口聚焦时）'
    print(f"普通音符输出：{output if args.send_keys else 'dry-run 日志'}；延迟 {delay_ms}ms")
    if args.flicks and args.output_backend == 'keyboard':
        print(f"flick 输出：qweruio；延迟 {delay_ms + flick_offset_ms}ms；"
              f"宏按键持续 {args.flick_hold_ms}ms；热键同步调整 tap/flick 延迟")
    if args.green_slides and args.output_backend == 'keyboard':
        print(f"绿色换轨：相邻双键保留；旧轨出现新 tap 时让出；跨多轨重叠 {args.slide_overlap_ms}ms")
    if args.output_backend == 'touch':
        print(f"连续滑条：{args.green_slides}；flick：{args.flicks}，延迟 {delay_ms + flick_offset_ms:g}ms，"
              f"滑动 {args.touch_flick_duration_ms:g}ms / 向上 {args.touch_flick_distance:g}px（900 高基准）")
    print(f"输入后端：{args.output_backend}；日志 key=asdfjkl 在触摸模式代表轨道，不会发送键盘事件")
    if not args.no_preview:
        print("预览获得焦点后：[ / ] 调整延迟 -/+10ms，空格暂停/恢复。")
    try:
        if not args.no_hotkeys:
            hotkeys = GlobalHotkeys(user)
            print("全局快捷键：F6/F7 -/+50ms；F8/F9 -/+10ms；F10 暂停/恢复；F11 退出；Ctrl+Shift+F12 导出 key 日志。", flush=True)
        with (nullcontext(sdk) if sdk else mss.mss()) as capture:
            while True:
                pacing_now = time.perf_counter()
                if frame_pacer.deadline is None:
                    frame_pacer.deadline = pacing_now
                start = pacing_now
                exit_requested = False
                for action in hotkeys.poll() if hotkeys else ():
                    if action == "exit":
                        exit_requested = True
                    elif action == "export-keys":
                        scheduler.log.export_keys()
                    elif action == "pause":
                        paused = not paused
                        reset_tracking()
                        scheduler.log(f"[control] {'PAUSED' if paused else 'RESUMED'} delay={delay_ms:.0f}ms")
                    else:
                        updated = max(0, -flick_offset_ms if args.flicks else 0, delay_ms + action)
                        change_delay(updated)
                        scheduler.log(f"[delay] {delay_ms:.0f}ms (pending taps updated)")
                if exit_requested:
                    break
                if sdk and needs_window and not user.IsWindow(hwnd):
                    scheduler.log("[exit] 目标窗口已关闭，正在退出。")
                    break
                region = sdk.region if sdk else capture_region(user, hwnd, args.crop)
                if judgment_monitor:
                    monitor_active = not paused and (sdk_mode or judgment_focus(hwnd))
                    judgment_monitor.set_region(region if monitor_active else None)
                if region is None:
                    reset_tracking()
                    if args.no_preview:
                        time.sleep(min(0.05, 1 / args.fps))
                        continue
                    frame = np.zeros((450, 800, 3), np.uint8)
                    cv2.putText(frame, "Target minimized: restore to resume", (25, 220),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 200, 255), 2)
                else:
                    if args.no_preview and args.region in ("top", "bottom"):
                        cap_band = frame_geometry(args, region['width'], region['height']).top_band
                        processing, captured = capture_top_only(region_capture or capture, region, args.process_width,
                                                                cap_band, judgment_monitor, canvas)
                    else:
                        original = capture.grab(region) if sdk else cv2.cvtColor(
                            np.asarray(capture.grab(region)), cv2.COLOR_BGRA2BGR)
                        captured = time.perf_counter()
                        if judgment_monitor and judgment_monitor.wants_frame(captured):
                            x1, y1, x2, y2 = judgment_monitor.bounds(region['width'], region['height'])
                            judgment_monitor.submit(original[y1:y2, x1:x2].copy(), captured)
                        processing = original
                        if original.shape[1] > args.process_width:
                            ratio = args.process_width / original.shape[1]
                            processing = cv2.resize(original, None, fx=ratio, fy=ratio,
                                                    interpolation=cv2.INTER_AREA)
                    if last_shape != processing.shape:
                        if last_shape is not None:
                            reset_tracking()
                        height, width = processing.shape[:2]
                        geom = frame_geometry(args, width, height)
                        pitch, origin = geom.pitch, geom.origin
                        scheduler.log(f"[geometry] frame={width}x{height} pitch={pitch:.2f}px "
                                      f"obs_y={geom.observation_y:.2f} conf_y={geom.confirmation_y:.2f} "
                                      f"vanishing_y={origin:.2f}")
                        last_shape = processing.shape
                    for target in (tracker, flick_tracker, green_controller.tracker):
                        target.spacing, target.vanishing_y = pitch, origin
                        target.spawn_y = geom.spawn_y
                        target.confirmation_y = geom.confirmation_y
                    if args.region in ("top", "bottom"):
                        result, artifacts = analyze_top_frame(processing, *geom.top_band,
                                                              geom.observation_y, geom.judgment_y,
                                                              render=not args.no_preview, green_holds=args.green_holds,
                                                              lane_spacing=pitch, flicks=args.flicks,
                                                              vanishing_y=origin, confirmation_y=geom.confirmation_y)
                    else:
                        result, artifacts = analyze_frame(processing, features_only=mode in (ord("1"), ord("4")),
                                                          render=not args.no_preview)
                        if args.green_holds:
                            support, _ = analyze_top_frame(processing, *geom.top_band,
                                                          geom.observation_y, geom.judgment_y,
                                                          render=False, green_holds=True,
                                                          lane_spacing=pitch, vanishing_y=origin)
                            result.update({key: support[key] for key in ("green_positions", "green_ribbon")})
                    bottom_band_win = (geom.map_y(args.bottom_band[0]), min(900.0, geom.map_y(args.bottom_band[1])))
                    bottom_notes = [] if args.no_preview else detect_bottom_blue(processing, *bottom_band_win)
                    stale = sdk_mode and not sdk.fresh()
                    active = not paused and not stale and (not args.send_keys or scheduler.keyboard.focused(hwnd))
                    state = 'ACTIVE' if active else ('PAUSED' if paused else 'STALE' if stale else 'PAUSED (focus MuMu)')
                    if active:
                        observation = geom.observation_y * processing.shape[0] / 900
                        yellow_holds = [n for n in result["yellow_notes"] if n["hold_connected"]]
                        yellow_taps = [n for n in result["yellow_notes"] if not n["hold_connected"]]
                        flick_events = []
                        tails = []
                        if args.flicks:
                            flick_events = flick_tracker.update(result["flick_notes"], processing.shape[1],
                                                                processing.shape[0], observation, captured)
                            if args.green_holds and not continuous_touch:
                                flick_events, tails = green_controller.flick_tails(flick_tracker, flick_events, captured)
                        if args.green_holds:
                            slide_options = {"positions": result["green_positions"]} if args.green_slides else {}
                            green_args = (result["green_nodes"] + yellow_holds, result["green_ribbon"],
                                          processing.shape[1], processing.shape[0], observation, captured)
                            if continuous_touch:
                                transitions, flick_events, tails = green_controller.update_frame(
                                    *green_args, **slide_options,
                                    flick_tracker=flick_tracker if args.flicks else None, flick_events=flick_events)
                            else:
                                transitions = green_controller.update(*green_args, **slide_options)
                            for note_id, lane, crossed, keys in tails:
                                scheduler.schedule_flick_tail(note_id, lane,
                                    crossed + (delay_ms + flick_offset_ms) / 1000, keys,
                                    release_ms=args.flick_tail_release_ms, offset_bounds=(20, 50))
                            for index, (action, token, lane, crossed) in enumerate(transitions):
                                final = not any(a == 'hold-up' and t.split(':')[0] == token.split(':')[0]
                                                for a, t, _, _ in transitions[index + 1:])
                                bounds = hold_offset_bounds(action, token) if args.output_backend == 'keyboard' else ((0, 20) if action == 'hold-up' else None)
                                scheduler.schedule_hold(action, token, lane, crossed + delay_ms / 1000,
                                                        final=final, offset_bounds=bounds)
                        events = tracker.update(result["blue_notes"] + yellow_taps, processing.shape[1],
                                                processing.shape[0], observation, captured)
                        if tracker.confirmation_y and delay_ms >= 200:
                            scheduler.watch_taps(tracker, captured, delay_ms)
                        for note_id, lane, crossing in events:
                            spare = green_controller.detach_spare_key(lane) if args.green_slides else None
                            scheduler.schedule(note_id, lane, crossing + delay_ms / 1000, release_token=spare)
                            if not args.no_preview:
                                scheduler.log(f"[cross] note={note_id} key={'asdfjkl'[lane]} delay={delay_ms:.0f}ms")
                        estimator.add_top(events)
                        if args.flicks:
                            for note_id, lane, crossing in flick_events:
                                scheduler.schedule_flick(note_id, lane, crossing + (delay_ms + flick_offset_ms) / 1000)
                                if not args.no_preview:
                                    scheduler.log(f"[flick-cross] note=F{note_id} key={'qweruio'[lane]} "
                                          f"delay={delay_ms + flick_offset_ms:.0f}ms", flush=True)
                        bottom_events = bottom_tracker.update(bottom_notes, processing.shape[1], processing.shape[0],
                                                              geom.map_y(bottom_y) * processing.shape[0] / 900, captured,
                                                              arrival_y=geom.judgment_y * processing.shape[0] / 900)
                        for lane, measured in estimator.add_bottom(bottom_events):
                            scheduler.log(f"[travel-estimate] key={'asdfjkl'[lane]} {measured:.1f}ms; {estimator.summary()}")
                        estimator.expire(captured)
                    else:
                        reset_tracking()
                    if judgment_monitor:
                        judgment_monitor.dispatch()
                    if scheduler.error:
                        raise RuntimeError(scheduler.error)
                    now = time.perf_counter()
                    frame_timing.add(captured, start, now)
                    if args.no_preview:
                        if now - last_report >= 2:
                            fps, frame_p95 = frame_timing.summary()
                            scheduler.log(f"[status] {fps:.1f} FPS cap:{(captured-start)*1000:.1f}ms "
                                  f"cv:{(now-captured)*1000:.1f}ms frame_p95:{frame_p95:.1f}ms delay:{delay_ms:.0f}ms "
                                  f"{frame_timing.stage_summary()} "
                                  f"{state} {scheduler.timing_summary()}")
                            last_report = now
                        remaining = frame_pacer.remaining(time.perf_counter())
                        if remaining > 0:
                            time.sleep(remaining)
                        continue
                    fps, frame_p95 = frame_timing.summary()
                    key = {ord("1"): "08_features.png", ord("2"): "04_overlay.png",
                           ord("3"): "06_relevant_only.png"}.get(mode)
                    frame = artifacts[key] if key else original
                    line = result["judgment_line"]
                    status = (f"{fps:.1f} FPS | B:{len(result['blue_notes'])} G:{len(result['green_nodes'])} "
                              f"F:{len(result['flick_notes'])} | {args.region} line:{line['y'] if line else 'missing'} "
                              f"| cap:{(captured-start)*1000:.1f}ms cv:{(now-captured)*1000:.1f}ms")
                    cv2.putText(frame, status, (15, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2)
                    cv2.putText(frame, f"{'SEND' if args.send_keys else 'DRY'} {state} "
                                f"delay:{delay_ms:.0f}ms hold:{args.hold_ms:.0f}ms", (15, 52),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 200, 255), 1)
                    cv2.putText(frame, estimator.summary(), (15, 74), cv2.FONT_HERSHEY_SIMPLEX,
                                .55, (40, 255, 90), 1)
                    fsx, fsy = frame.shape[1] / processing.shape[1], frame.shape[0] / processing.shape[0]
                    for note in bottom_notes:
                        x, y = round(note['x'] * fsx), round(note['y'] * fsy)
                        w, h = round(note['width'] * fsx), round(note['height'] * fsy)
                        cv2.rectangle(frame, (x, y), (x + w, y + h), (255, 210, 0), 1)
                    by = round(geom.map_y(bottom_y) * frame.shape[0] / 900)
                    cv2.line(frame, (0, by), (frame.shape[1] - 1, by), (120, 180, 120), 1)
                    draw_bottom_keys(frame, geom.judgment_y, args.key_x)
                    # Show both calibrated depths, even in the raw preview.
                    canvas_sx, canvas_sy = frame.shape[1] / 1600, frame.shape[0] / 900
                    if geom.confirmation_y:
                        cy = round(geom.confirmation_y * canvas_sy)
                        cp = LaneGeometry(geom.observation_y, pitch, origin).pitch(geom.confirmation_y)
                        for lane in range(7):
                            cx = round((800 + (lane - 3) * cp) * canvas_sx)
                            cv2.line(frame, (cx, cy - 5), (cx, cy + 5), (255, 170, 80), 1)
                    for lane, letter in enumerate("asdfjkl"):
                        x = round((800 + (lane - 3) * pitch) * canvas_sx)
                        y = round(geom.observation_y * canvas_sy)
                        cv2.line(frame, (x, y - 5), (x, y + 5), (255, 255, 255), 1)
                        cv2.putText(frame, letter, (x - 4, y + 18), cv2.FONT_HERSHEY_SIMPLEX,
                                    0.4, (255, 255, 255), 1)
                scale = min(1.0, args.preview_width / frame.shape[1])
                if scale < 1:
                    frame = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
                cv2.imshow(name, frame)
                delay = max(1, round(frame_pacer.remaining(time.perf_counter()) * 1000))
                key = cv2.waitKey(delay) & 0xFF
                if key in (27, ord("q"), ord("Q")) or cv2.getWindowProperty(name, cv2.WND_PROP_VISIBLE) < 1:
                    break
                if key in map(ord, "1234"):
                    mode = key
                if key in (ord("["), ord("]"), ord(" ")):
                    if key == ord(" "):
                        paused = not paused
                        reset_tracking()
                    else:
                        updated = max(0, -flick_offset_ms if args.flicks else 0,
                                      delay_ms + (10 if key == ord("]") else -10))
                        change_delay(updated)
                    scheduler.log(f"[control] delay={delay_ms:.0f}ms paused={paused}")
    finally:
        if hotkeys:
            hotkeys.close()
        if not args.no_preview:
            cv2.destroyAllWindows()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("已停止，取消待输出按键并释放已按下的键。")
    except (RuntimeError, mss.exception.ScreenShotError) as exc:
        print(f"捕捉失败：{exc}", file=sys.stderr)
        sys.exit(1)
