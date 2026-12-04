# -*- coding: utf-8 -*-
"""Capture the VCMI client window while it sits *off-screen*.

Verified 2026-10-21 on VCMI 1.7.5 (SDL2/OpenGL, window at x=-2989):
`PrintWindow(hwnd, PW_RENDERFULLCONTENT)` DOES return the real frame — no focus
needed, no window visibility needed.  Two gotchas handled here:

  * DPI awareness: without `SetProcessDPIAware()` Windows virtualises the window
    to 2/3 size (1024x768 -> 682x512); we force awareness and return physical px.
  * PrintWindow paints the *whole window* (title bar included) into the bitmap,
    so the client area must be cropped out by the client-vs-window offset.

`mss` capture is kept as a fallback for the on-screen dev mode.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import sys
from time import perf_counter_ns

user32 = ctypes.WinDLL('user32', use_last_error=True)
gdi32 = ctypes.WinDLL('gdi32')
user32.SetProcessDPIAware()

WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)


class _BitmapInfoHeader(ctypes.Structure):
    # 32-bit BI_RGB has no palette. A negative height gives top-down BGRX rows.
    _fields_ = [('size', wt.DWORD), ('width', wt.LONG), ('height', wt.LONG),
                ('planes', wt.WORD), ('bpp', wt.WORD), ('compression', wt.DWORD),
                ('image_size', wt.DWORD), ('x_ppm', wt.LONG), ('y_ppm', wt.LONG),
                ('colors_used', wt.DWORD), ('colors_important', wt.DWORD)]


def _signature(func, result, *args):
    func.argtypes = args
    func.restype = result


_signature(user32.GetWindowRect, wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
_signature(user32.GetClientRect, wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
_signature(user32.ClientToScreen, wt.BOOL, wt.HWND, ctypes.POINTER(wt.POINT))
_signature(user32.GetDC, wt.HDC, wt.HWND)
_signature(user32.ReleaseDC, ctypes.c_int, wt.HWND, wt.HDC)
_signature(user32.PrintWindow, wt.BOOL, wt.HWND, wt.HDC, wt.UINT)
_signature(gdi32.CreateCompatibleDC, wt.HDC, wt.HDC)
_signature(gdi32.CreateCompatibleBitmap, wt.HBITMAP, wt.HDC, ctypes.c_int, ctypes.c_int)
_signature(gdi32.CreateDIBSection, wt.HBITMAP, wt.HDC, ctypes.POINTER(_BitmapInfoHeader),
           wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD)
_signature(gdi32.SelectObject, wt.HANDLE, wt.HDC, wt.HANDLE)
_signature(gdi32.GetBitmapBits, wt.LONG, wt.HBITMAP, wt.LONG, ctypes.c_void_p)
_signature(gdi32.DeleteObject, wt.BOOL, wt.HANDLE)
_signature(gdi32.DeleteDC, wt.BOOL, wt.HDC)
_signature(gdi32.GdiFlush, wt.BOOL)


def find_window(title_prefix='VCMI'):
    """First visible top-level window whose title starts with `title_prefix`."""
    out = []

    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n == 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        if buf.value.startswith(title_prefix):
            out.append((hwnd, buf.value))
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def window_process_id(hwnd):
    """Owning process id of a top-level window."""
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(wt.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def find_window_for_pid(pid, title_prefix='VCMI'):
    """Candidate VCMI windows owned by *pid* (visible/non-minimized first).

    A screenshot must bind to the CURRENT session's client process, not to whatever window is
    first in EnumWindows order.  Hidden/minimized windows are still reported so the caller can
    return a precise stale/unavailable error instead of trusting an older surface.
    """
    out = []

    def cb(hwnd, _):
        n = user32.GetWindowTextLengthW(hwnd)
        title = ''
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value
        if title_prefix and not title.startswith(title_prefix):
            return True
        if window_process_id(hwnd) != int(pid):
            return True
        out.append((hwnd, title, bool(user32.IsWindowVisible(hwnd)),
                    bool(user32.IsIconic(hwnd))))
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    out.sort(key=lambda item: (not item[2], item[3], item[0]))
    return out


def client_geometry(hwnd):
    """(client_w, client_h, client_screen_x, client_screen_y)."""
    cr = wt.RECT(); user32.GetClientRect(hwnd, ctypes.byref(cr))
    pt = wt.POINT(0, 0); user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return cr.right - cr.left, cr.bottom - cr.top, pt.x, pt.y


class GdiCapture:
    """One capture thread owns the surface and releases it on failure, resize or stop.

    The five stage totals cover successful grabs. For a DIB, bitmap_readback times the
    GDI flush and rgb_crop includes reading and decoding the mapped client pixels.
    """

    def __init__(self, bitmap: str):
        if bitmap not in ('compatible', 'dib'):
            raise ValueError(f'unsupported GDI bitmap: {bitmap}')
        self.bitmap = bitmap
        self._key = self._dc = self._bitmap = self._previous = self._bits = None
        self.allocations = self.failures = self.flag_retries = 0
        self.last_error = None
        self.stages = {name: {'calls': 0, 'total_ms': 0.0, 'max_ms': 0.0}
                       for name in ('prepare', 'print_window', 'bitmap_readback', 'rgb_crop', 'release')}

    def _open(self, hwnd, width, height):
        dc = user32.GetDC(hwnd)
        if not dc:
            raise OSError('GetDC failed')
        try:
            self._dc = gdi32.CreateCompatibleDC(dc)
            if not self._dc:
                raise OSError('CreateCompatibleDC failed')
            if self.bitmap == 'dib':
                header = _BitmapInfoHeader(ctypes.sizeof(_BitmapInfoHeader), width, -height, 1, 32)
                address = ctypes.c_void_p()
                self._bitmap = gdi32.CreateDIBSection(dc, ctypes.byref(header), 0,
                                                      ctypes.byref(address), None, 0)
                if not self._bitmap or not address.value:
                    raise OSError('CreateDIBSection failed')
                self._bits = (ctypes.c_ubyte * (width * height * 4)).from_address(address.value)
            else:
                self._bitmap = gdi32.CreateCompatibleBitmap(dc, width, height)
                if not self._bitmap:
                    raise OSError('CreateCompatibleBitmap failed')
            previous = gdi32.SelectObject(self._dc, self._bitmap)
            if not previous or previous == ctypes.c_void_p(-1).value:
                raise OSError('SelectObject failed')
            self._previous = previous
            self._key = (hwnd, width, height)
            self.allocations += 1
        finally:
            user32.ReleaseDC(hwnd, dc)

    def close(self):
        self._bits = None
        if self._previous:
            gdi32.SelectObject(self._dc, self._previous)
        if self._dc:
            gdi32.DeleteDC(self._dc)
        if self._bitmap:
            gdi32.DeleteObject(self._bitmap)
        self._key = self._dc = self._bitmap = self._previous = None

    def grab(self, hwnd, pw_flag=2):
        from PIL import Image

        start = perf_counter_ns()
        try:
            wr = wt.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(wr)):
                raise OSError('GetWindowRect failed')
            ww, wh = wr.right - wr.left, wr.bottom - wr.top
            cw, ch, cx, cy = client_geometry(hwnd)
            x, y = cx - wr.left, cy - wr.top
            if min(ww, wh, cw, ch) <= 0:
                raise OSError('empty window or client rectangle')
            if self._key != (hwnd, ww, wh):
                self.close()
                self._open(hwnd, ww, wh)
            if self._bits is not None:
                # Partial paints must never inherit pixels from the preceding frame.
                ctypes.memset(self._bits, 0, len(self._bits))
            prepared = perf_counter_ns()
            if not user32.PrintWindow(hwnd, self._dc, pw_flag):
                self.flag_retries += 1
                if not user32.PrintWindow(hwnd, self._dc, 0):
                    raise OSError('PrintWindow failed')
            printed = perf_counter_ns()
            bits = self._bits
            if bits is None:
                bits = ctypes.create_string_buffer(ww * wh * 4)
                if gdi32.GetBitmapBits(self._bitmap, len(bits), bits) != len(bits):
                    raise OSError('incomplete PrintWindow bitmap')
            elif not gdi32.GdiFlush():
                raise OSError('GdiFlush failed before reading DIB pixels')
            read = perf_counter_ns()
            if self.bitmap == 'dib' and 0 <= x <= ww - cw and 0 <= y <= wh - ch:
                rows = memoryview(bits).cast('B')[(y * ww + x) * 4:]
                image = Image.frombytes('RGB', (cw, ch), rows, 'raw', 'BGRX', ww * 4)
            else:
                image = Image.frombytes('RGB', (ww, wh), bits, 'raw', 'BGRX')
                if (x, y, cw, ch) != (0, 0, ww, wh):
                    image = image.crop((x, y, x + cw, y + ch))
            converted = perf_counter_ns()
            del bits  # Charge destruction of the per-frame compatible readback buffer to release.
        except BaseException as exc:
            self.close()
            self.failures += 1
            self.last_error = f'{type(exc).__name__}: {exc}'
            raise
        if self.bitmap == 'compatible':
            self.close()
        marks = (start, prepared, printed, read, converted, perf_counter_ns())
        for row, a, b in zip(self.stages.values(), marks, marks[1:]):
            ms = (b - a) / 1e6
            row['calls'] += 1
            row['total_ms'] += ms
            row['max_ms'] = max(row['max_ms'], ms)
        return image

    def report(self):
        return {'bitmap': self.bitmap, 'allocations': self.allocations, 'failures': self.failures,
                'last_error': self.last_error, 'flag_retries': self.flag_retries,
                'stages': {k: {field: round(v, 3) for field, v in row.items()}
                           for k, row in self.stages.items()}}


def grab(hwnd, pw_flag=2):
    """One-shot PrintWindow screenshot. The returned RGB pixels own their storage."""
    return GdiCapture('compatible').grab(hwnd, pw_flag)


def grab_screen(hwnd):
    """mss capture of the window region — only meaningful when it is on-screen."""
    import mss
    from PIL import Image
    cw, ch, cx, cy = client_geometry(hwnd)
    with mss.mss() as sct:
        img = sct.grab({'left': cx, 'top': cy, 'width': cw, 'height': ch})
    return Image.frombytes('RGB', (img.width, img.height), img.rgb)


def liveness(hwnd, interval=1.0):
    """Pixel-diff between two captures; 0 means the render loop is frozen."""
    import numpy as np
    a = np.asarray(grab(hwnd).convert('L')).astype(int)
    import time; time.sleep(interval)
    b = np.asarray(grab(hwnd).convert('L')).astype(int)
    return int((np.abs(a - b) > 8).sum())


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    wins = find_window()
    if not wins:
        print('no VCMI window'); raise SystemExit(1)
    hwnd, title = wins[0]
    print(f'hwnd={hwnd:#x} title={title!r} client={client_geometry(hwnd)[:2]}')
    print('liveness:', liveness(hwnd))
    out = sys.argv[1] if len(sys.argv) > 1 else 'var/shots/vcmi.png'
    grab(hwnd).save(out)
    print('saved', out)
