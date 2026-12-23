"""Record lossless detector inputs from a Windows game window, independently."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import subprocess
import time

import cv2
import mss
import numpy as np

from .common import ROOT, RecordingWriter, finite_positive, runtime, settings_from


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, help='默认读取项目 config.toml；不存在时使用程序默认值')
    parser.add_argument('--output', type=Path, help='新建录制目录，已有目录不会覆盖')
    parser.add_argument('--seconds', type=finite_positive, default=120, help='采集秒数，默认120；Ctrl+C提前结束')
    parser.add_argument('--countdown', type=float, default=3, help='开始前倒计时秒数')
    parser.add_argument('--queue-size', type=int, default=32)
    parser.add_argument('--list', action='store_true', help='列出窗口后退出')
    parser.add_argument('game_args', nargs=argparse.REMAINDER, help='在 -- 后覆盖主程序参数')
    options = parser.parse_args(argv)
    if not 0 <= options.countdown <= 60 or options.queue_size <= 0:
        parser.error('countdown 需在0..60，queue-size须为正')
    overrides = options.game_args
    if overrides[:1] == ['--']:
        overrides = overrides[1:]
    values = settings_from(options.config, overrides)
    args = runtime(values)
    from auto_gbp.live_preview import (windows_api, list_windows, capture_region,
                                       BandCanvas, capture_top_only, FramePacer)
    from auto_gbp.region_capture import RegionCapture
    sdk_mode = args.capture_backend == 'mumu'
    if options.list or not sdk_mode:
        user = windows_api()
        items = list_windows(user)
    if options.list:
        for hwnd, title in items:
            print(f'0x{hwnd:X}  {title}')
        if not items:
            print('当前执行会话未发现可见窗口。请在游戏所在的桌面终端运行采集器。')
        return
    if sdk_mode:
        title = f'MuMu SDK 实例 {args.mumu_instance} 显示器 {args.mumu_display}'
    else:
        matches = [(h, t) for h, t in items if h == args.hwnd] if args.hwnd else [
            (h, t) for h, t in items if args.title.lower() in t.lower()]
        if len(matches) != 1:
            parser.error(f'找到 {len(matches)} 个窗口；用 --list 查看，然后在 -- 后指定 --hwnd')
        hwnd, title = matches[0]
    directory = options.output or ROOT / 'devtools' / 'data' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    try:
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT,
                                           text=True, stderr=subprocess.DEVNULL).strip()
        dirty = bool(subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT, text=True))
    except (OSError, subprocess.CalledProcessError):
        revision, dirty = None, None
    hint = '请保持模拟器渲染' if sdk_mode else '请保持窗口可见'
    print(f'{options.countdown:g} 秒后采集 {title}，{hint}，Ctrl+C 结束。', flush=True)
    time.sleep(options.countdown)
    cv2.setNumThreads(args.cv_threads)
    writer = RecordingWriter(directory, dict(
        created_at=datetime.now().astimezone().isoformat(), settings=values,
        effective_settings=vars(args), opencv_version=cv2.__version__, numpy_version=np.__version__,
        window_title=title, git_commit=revision, git_dirty=dirty,
        timestamp_basis='perf_counter immediately after screen copy; relative milliseconds',
        pixels='lossless BGR detector canvas; top/bottom modes contain black outside captured ROI',
    ), options.queue_size)
    origin = time.perf_counter()
    pacer = FramePacer(args.fps)
    canvas = BandCanvas()
    segment, geometry, interrupted = 0, None, False
    next_report = origin + 2
    successful = False
    try:
        with ExitStack() as stack:
            if sdk_mode:
                from auto_gbp.mumu_capture import MuMuCapture
                full_capture = band_capture = stack.enter_context(
                    MuMuCapture(args.mumu_path, args.mumu_instance, args.mumu_display))
            else:
                full_capture = stack.enter_context(mss.mss())
                band_capture = stack.enter_context(RegionCapture())
            while time.perf_counter() - origin < options.seconds:
                region = full_capture.region if sdk_mode else capture_region(user, hwnd, args.crop)
                if region is None:
                    interrupted = True
                    time.sleep(.05)
                    continue
                current = region['width'], region['height']
                if interrupted or (geometry is not None and current != geometry):
                    segment += 1
                geometry, interrupted = current, False
                if args.region in ('top', 'bottom'):
                    image, captured = capture_top_only(band_capture, region, args.process_width, args.top_band,
                                                       None, canvas)
                else:
                    image = full_capture.grab(region) if sdk_mode else cv2.cvtColor(
                        np.asarray(full_capture.grab(region)), cv2.COLOR_BGRA2BGR)
                    captured = time.perf_counter()
                    if image.shape[1] > args.process_width:
                        scale = args.process_width / image.shape[1]
                        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
                writer.submit(image, (captured - origin) * 1000, segment)
                now = time.perf_counter()
                if now >= next_report:
                    print(f'{now-origin:.1f}s  saved={writer.saved} dropped={writer.dropped}', flush=True)
                    next_report = now + 2
                time.sleep(max(0., pacer.remaining(time.perf_counter())))
        successful = True
    except KeyboardInterrupt:
        successful = True
    finally:
        writer.close(complete=successful)
    print(f'录制保存至 {writer.path.resolve()}；{writer.saved} 帧，丢弃 {writer.dropped} 帧。')


if __name__ == '__main__':
    main()
