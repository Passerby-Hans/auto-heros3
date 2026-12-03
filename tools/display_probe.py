# -*- coding: utf-8 -*-
"""List Windows displays (adapter/monitor strings) and SDL2 display indices.

SDL indices are exactly what VCMI's settings.json "video.displayIndex" expects; the
`--agent-start` launcher patches that setting when `display_index` is passed.
"""
from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path

ROOT = Path(r'E:\Hans_Files\auto-heros3')
SDL = ROOT / 'vendor' / 'vcmi-src' / 'build' / 'bin' / 'SDL2.dll'

user32 = ctypes.WinDLL('user32', use_last_error=True)


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ('cb', wintypes.DWORD),
        ('DeviceName', wintypes.WCHAR * 32),
        ('DeviceString', wintypes.WCHAR * 128),
        ('StateFlags', wintypes.DWORD),
        ('DeviceID', wintypes.WCHAR * 128),
        ('DeviceKey', wintypes.WCHAR * 128),
    ]


class DEVMODEW(ctypes.Structure):
    _fields_ = [
        ('dmDeviceName', wintypes.WCHAR * 32),
        ('dmSpecVersion', wintypes.WORD),
        ('dmDriverVersion', wintypes.WORD),
        ('dmSize', wintypes.WORD),
        ('dmDriverExtra', wintypes.WORD),
        ('dmFields', wintypes.DWORD),
        ('dmPositionX', wintypes.LONG),
        ('dmPositionY', wintypes.LONG),
        ('dmDisplayOrientation', wintypes.DWORD),
        ('dmDisplayFixedOutput', wintypes.DWORD),
        ('dmColor', wintypes.SHORT),
        ('dmDuplex', wintypes.SHORT),
        ('dmYResolution', wintypes.SHORT),
        ('dmTTOption', wintypes.SHORT),
        ('dmCollate', wintypes.SHORT),
        ('dmFormName', wintypes.WCHAR * 32),
        ('dmLogPixels', wintypes.WORD),
        ('dmBitsPerPel', wintypes.DWORD),
        ('dmPelsWidth', wintypes.DWORD),
        ('dmPelsHeight', wintypes.DWORD),
        ('dmDisplayFlags', wintypes.DWORD),
        ('dmDisplayFrequency', wintypes.DWORD),
    ]


def win_displays() -> None:
    i = 0
    print('--- Windows displays (EnumDisplayDevices) ---')
    while True:
        dd = DISPLAY_DEVICEW()
        dd.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        if not user32.EnumDisplayDevicesW(None, i, ctypes.byref(dd), 0):
            break
        if dd.StateFlags & 0x1:  # DISPLAY_DEVICE_ATTACHED_TO_DESKTOP
            dm = DEVMODEW()
            dm.dmSize = ctypes.sizeof(DEVMODEW)
            mode = ''
            if user32.EnumDisplaySettingsW(dd.DeviceName, -1, ctypes.byref(dm)):
                mode = (f'{dm.dmPelsWidth}x{dm.dmPelsHeight}@'
                        f'{dm.dmDisplayFrequency} at ({dm.dmPositionX},{dm.dmPositionY})')
            print(f'  [{i}] {dd.DeviceName}: {dd.DeviceString} | {mode} flags=0x{dd.StateFlags:x}')
        i += 1


def sdl_displays() -> None:
    print('--- SDL2 displays (display_index as VCMI expects) ---')
    os.add_dll_directory(str(SDL.parent))
    sdl = ctypes.CDLL(str(SDL))
    sdl.SDL_GetNumVideoDisplays.restype = ctypes.c_int
    sdl.SDL_GetDisplayName.restype = ctypes.c_char_p
    sdl.SDL_GetDisplayName.argtypes = [ctypes.c_int]

    class SDL_Rect(ctypes.Structure):
        _fields_ = [('x', ctypes.c_int), ('y', ctypes.c_int),
                    ('w', ctypes.c_int), ('h', ctypes.c_int)]

    class SDL_DisplayMode(ctypes.Structure):
        _fields_ = [('format', ctypes.c_uint32), ('w', ctypes.c_int), ('h', ctypes.c_int),
                    ('refresh_rate', ctypes.c_int), ('driverdata', ctypes.c_void_p)]

    if sdl.SDL_Init(0x20) != 0:  # SDL_INIT_VIDEO
        print('  SDL_Init failed:', sdl.SDL_GetError())
        return
    count = sdl.SDL_GetNumVideoDisplays()
    print(f'  count={count}')
    for idx in range(count):
        name = sdl.SDL_GetDisplayName(idx)
        rect = SDL_Rect()
        sdl.SDL_GetDisplayBounds(idx, ctypes.byref(rect))
        mode = SDL_DisplayMode()
        sdl.SDL_GetCurrentDisplayMode(idx, ctypes.byref(mode))
        print(f'  [{idx}] {name.decode("utf-8", "replace") if name else "?"} '
              f'bounds=({rect.x},{rect.y},{rect.w},{rect.h}) '
              f'mode={mode.w}x{mode.h}@{mode.refresh_rate}Hz')
    sdl.SDL_Quit()


if __name__ == '__main__':
    win_displays()
    try:
        sdl_displays()
    except OSError as exc:
        print('SDL probe failed:', exc)
