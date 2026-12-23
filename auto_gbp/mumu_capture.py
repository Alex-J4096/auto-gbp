"""Read Android display pixels using the SDK bundled with MuMu for Windows."""
import ctypes as c
from pathlib import Path
import time

import cv2
import numpy as np


def install_root():
    import winreg

    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for name in ('MuMuPlayer', 'MuMuPlayer-12.0'):
            key = 'SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\' + name
            try:
                with winreg.OpenKey(hive, key) as entry:
                    path = winreg.QueryValueEx(entry, 'InstallLocation')[0]
                    if path:
                        return Path(path)
            except OSError:
                continue
    raise RuntimeError('未自动找到 MuMu，请填写 MuMu 安装根目录（--mumu-path）')


def load_sdk(root):
    if c.sizeof(c.c_void_p) != 8:
        raise RuntimeError('MuMu SDK 需要 64 位 Python')
    for subdir in ('nx_device/15.0', 'nx_device/12.0', '.'):
        path = root / subdir / 'shell/sdk/external_renderer_ipc.dll'
        if path.is_file():
            break
    else:
        raise RuntimeError(f'{root} 下找不到 external_renderer_ipc.dll，请检查 MuMu 安装根目录')
    try:
        dll = c.CDLL(str(path))
        dll.nemu_connect.argtypes = [c.c_wchar_p, c.c_int]
        dll.nemu_connect.restype = c.c_int
        dll.nemu_disconnect.argtypes = [c.c_int]
        dll.nemu_disconnect.restype = None
        dll.nemu_capture_display.argtypes = [
            c.c_int, c.c_int, c.c_int, c.POINTER(c.c_int), c.POINTER(c.c_int), c.c_void_p]
        dll.nemu_capture_display.restype = c.c_int
        return dll
    except (OSError, AttributeError) as exc:
        raise RuntimeError(f'无法加载 MuMu 截图接口 {path}：{exc}') from exc


class MuMuCapture:
    """One bottom-up RGBA transfer per frame, even with separate judgment ROI."""

    def __init__(self, path=None, instance=0, display=0):
        root = (Path(path) if path else install_root()).resolve()
        self.sdk = load_sdk(root)
        self.display = display
        self.handle = self.sdk.nemu_connect(str(root), instance)
        if self.handle <= 0:
            raise RuntimeError(f'无法连接 MuMu 实例 {instance}，请确认实例已启动、编号及安装目录正确：{root}')
        self.changed_at = None
        self.previous = None
        try:
            self.width, self.height = self._capture(0, None)
            if min(self.width, self.height) <= 0 or self.width * self.height > 8192 * 8192:
                raise RuntimeError(f'MuMu 返回的画面尺寸异常：{self.width}×{self.height}')
            self.pixels = np.empty((self.height, self.width, 4), dtype=np.uint8)
            self.region = dict(left=0, top=0, width=self.width, height=self.height)
        except BaseException:
            self.close()
            raise

    def _capture(self, size, data):
        width, height = c.c_int(), c.c_int()
        status = self.sdk.nemu_capture_display(
            self.handle, self.display, size, c.byref(width), c.byref(height), data)
        if status:
            self.changed_at = None
            raise RuntimeError(f'MuMu 截图失败（显示器 {self.display}，错误码 {status}），'
                               '请检查实例、屏幕编号及分辨率后重新启动识别')
        return width.value, height.value

    def grab_regions(self, regions):
        size = self._capture(self.pixels.nbytes, self.pixels.ctypes.data)
        if size != (self.width, self.height):
            self.changed_at = None
            raise RuntimeError('MuMu 分辨率发生变化，请恢复横屏后重新启动识别')
        # The scheduler also queries this clock while the capture thread is blocked.
        sample = self.pixels[::16, ::16]
        if self.previous is None:
            self.previous = sample.copy()
        elif not np.array_equal(sample, self.previous):
            np.copyto(self.previous, sample)
            self.changed_at = time.perf_counter()
        blocks = []
        for region in regions:
            x, y, w, h = (region[k] for k in ('left', 'top', 'width', 'height'))
            if min(x, y) < 0 or min(w, h) <= 0 or x+w > self.width or y+h > self.height:
                raise RuntimeError('截图区域超出 MuMu 画面')
            raw = self.pixels[self.height-y-h:self.height-y, x:x+w]
            bgr = cv2.cvtColor(raw, cv2.COLOR_RGBA2BGR)
            cv2.flip(bgr, 0, dst=bgr)
            blocks.append(bgr)
        return blocks

    def grab(self, region):
        return self.grab_regions([region])[0]

    def fresh(self, hwnd=None):
        changed = self.changed_at
        return changed is not None and time.perf_counter() - changed < .35

    def close(self):
        self.changed_at = None
        if self.handle:
            self.sdk.nemu_disconnect(self.handle)
            self.handle = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
