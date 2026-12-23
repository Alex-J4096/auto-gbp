"""Windows capture of disjoint rectangles with one clipped screen transfer.

The backing DIB spans the bounding box, but only requested rectangles are
painted and copied to Python. No private MSS interfaces are used.
"""
import ctypes as c
from ctypes import wintypes as w

import cv2
import numpy as np


class BitmapHeader(c.Structure):
    _fields_ = [('size', w.DWORD), ('width', w.LONG), ('height', w.LONG),
                ('planes', w.WORD), ('bits', w.WORD), ('compression', w.DWORD),
                ('image_size', w.DWORD), ('xppm', w.LONG), ('yppm', w.LONG),
                ('colors', w.DWORD), ('important', w.DWORD)]


class BitmapInfo(c.Structure):
    _fields_ = [('header', BitmapHeader), ('colors', w.DWORD)]


class RegionCapture:
    def __init__(self):
        self.gdi = c.WinDLL('gdi32', use_last_error=True)
        self.user = c.WinDLL('user32', use_last_error=True)
        signatures = {
            'GetDC': (self.user, [w.HWND], w.HDC),
            'ReleaseDC': (self.user, [w.HWND, w.HDC], c.c_int),
            'CreateCompatibleDC': (self.gdi, [w.HDC], w.HDC),
            'DeleteDC': (self.gdi, [w.HDC], w.BOOL),
            'CreateDIBSection': (self.gdi, [w.HDC, c.POINTER(BitmapInfo), w.UINT,
                                          c.POINTER(c.c_void_p), w.HANDLE, w.DWORD], w.HBITMAP),
            'SelectObject': (self.gdi, [w.HDC, w.HANDLE], w.HANDLE),
            'DeleteObject': (self.gdi, [w.HANDLE], w.BOOL),
            'CreateRectRgn': (self.gdi, [c.c_int] * 4, w.HANDLE),
            'CombineRgn': (self.gdi, [w.HANDLE, w.HANDLE, w.HANDLE, c.c_int], c.c_int),
            'SelectClipRgn': (self.gdi, [w.HDC, w.HANDLE], c.c_int),
            'BitBlt': (self.gdi, [w.HDC, c.c_int, c.c_int, c.c_int, c.c_int,
                                w.HDC, c.c_int, c.c_int, w.DWORD], w.BOOL),
            'GdiFlush': (self.gdi, [], w.BOOL),
        }
        for name, (library, args, result) in signatures.items():
            function = getattr(library, name)
            function.argtypes, function.restype = args, result
        self.source = self.destination = self.bitmap = self.original = None
        self.geometry = None
        self.pixels = None
        try:
            self.source = self._check(self.user.GetDC(None))
            self.destination = self._check(self.gdi.CreateCompatibleDC(self.source))
        except Exception:
            self.close()
            raise

    @staticmethod
    def _check(value):
        if not value:
            raise RuntimeError(f'区域截图 Windows API 失败：{c.get_last_error()}')
        return value

    def _configure(self, width, height, rectangles):
        geometry = width, height, tuple(rectangles)
        if geometry == self.geometry:
            return
        if self.bitmap:
            self.gdi.SelectObject(self.destination, self.original)
            self.gdi.DeleteObject(self.bitmap)
            self.bitmap = None
            self.pixels = None
        info = BitmapInfo()
        info.header = BitmapHeader(c.sizeof(BitmapHeader), width, -height, 1, 32)
        bits = c.c_void_p()
        self.bitmap = self._check(self.gdi.CreateDIBSection(
            self.destination, c.byref(info), 0, c.byref(bits), None, 0))
        previous = self._check(self.gdi.SelectObject(self.destination, self.bitmap))
        self.original = self.original or previous
        buffer = (c.c_ubyte * (width * height * 4)).from_address(bits.value)
        self.pixels = np.ctypeslib.as_array(buffer).reshape(height, width, 4)
        clip = self._check(self.gdi.CreateRectRgn(0, 0, 0, 0))
        try:
            for rectangle in rectangles:
                part = self._check(self.gdi.CreateRectRgn(*rectangle))
                try:
                    self._check(self.gdi.CombineRgn(clip, clip, part, 2))  # RGN_OR
                finally:
                    self.gdi.DeleteObject(part)
            self._check(self.gdi.SelectClipRgn(self.destination, clip))
        finally:
            self.gdi.DeleteObject(clip)
        self.geometry = geometry

    def grab_regions(self, regions):
        if not regions or any(min(r['width'], r['height']) <= 0 for r in regions):
            raise ValueError('截图区域不能为空，宽高必须为正')
        left, top = min(r['left'] for r in regions), min(r['top'] for r in regions)
        right = max(r['left'] + r['width'] for r in regions)
        bottom = max(r['top'] + r['height'] for r in regions)
        rectangles = [(r['left']-left, r['top']-top,
                       r['left']-left+r['width'], r['top']-top+r['height']) for r in regions]
        self._configure(right-left, bottom-top, rectangles)
        self._check(self.gdi.BitBlt(self.destination, 0, 0, right-left, bottom-top,
                                  self.source, left, top, 0x40CC0020))
        self._check(self.gdi.GdiFlush())
        return [cv2.cvtColor(self.pixels[y1:y2, x1:x2], cv2.COLOR_BGRA2BGR)
                for x1, y1, x2, y2 in rectangles]

    def close(self):
        self.pixels = None
        if self.bitmap:
            self.gdi.SelectObject(self.destination, self.original)
            self.gdi.DeleteObject(self.bitmap)
            self.bitmap = None
        if self.destination:
            self.gdi.DeleteDC(self.destination)
            self.destination = None
        if self.source:
            self.user.ReleaseDC(None, self.source)
            self.source = None
        self.geometry = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
