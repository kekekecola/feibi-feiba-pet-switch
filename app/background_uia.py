"""An owned, invisible native settings window for focus-free pet selection."""
from __future__ import annotations

from contextlib import contextmanager
import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import logging
import os
import re
from pathlib import Path
import time
import threading

import native_uia as native
import msaa_controls
import ui_labels

from paths import CONTROL_ROOM_WINDOW_PROPERTY, RUNTIME
STATE = RUNTIME / "background-settings.json"
MENU_LEASE = RUNTIME / "connect-menu.json"
MARKER = "FeibiNativeBackgroundSettings"
MARKER_VALUE = 0x46484942
PARKED_STYLES = 0x00080000 | 0x08000000 | 0x80 | 0x20
CARD_SCAN_INTERVAL = .8
PREPARED_CARDS_MAX_AGE = .6
FOREGROUND_GRACE_SECONDS = .35
TASKBAR_WAIT_SECONDS = 12
TASKBAR_WINDOW_CLASSES = frozenset({
    'Shell_TrayWnd', 'Shell_SecondaryTrayWnd', 'NotifyIconOverflowWindow',
    'TopLevelWindowForOverflowXamlIsland',
})
HELPER_RETRY_MAX_AGE = 30
RETRY_QUIET_SECONDS = .75
RETRY_QUIET_BUDGET = 2
_next_recovery_scan = 0


class ParkingError(RuntimeError):
    def __init__(self, reason, window=None):
        super().__init__('辅助窗口未安全停放，请回到 Codex 主窗口后按一次快捷键。')
        self.details = {'kind': 'helper_parking', 'reason': reason}
        if window:
            self.details.update(rect=list(window.rect), dpi=window.dpi, exstyle=window.exstyle)


class SetupRouteUnavailable(RuntimeError):
    """The helper never exposed navigation or usable pet cards."""

    def __init__(self, destination=None):
        if destination == 'pets':
            super().__init__('后台设置尚未显示宠物入口。')
        else:
            super().__init__('辅助 GPT 窗口尚未加载完成。')
        self.details = {'kind': 'helper_not_ready', 'reason': 'setup_route_unavailable'}
        if destination is not None:
            self.details['destination'] = destination


def api():
    windows = native.Windows()
    u = windows.user32
    u.GetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    u.GetPropW.restype = wintypes.HANDLE
    u.GetShellWindow.argtypes = []
    u.GetShellWindow.restype = wintypes.HWND
    u.SetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE]
    u.SetPropW.restype = wintypes.BOOL
    u.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
    u.SetLayeredWindowAttributes.restype = wintypes.BOOL
    u.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
    u.MonitorFromRect.restype = wintypes.HMONITOR
    u.IsZoomed.argtypes = [wintypes.HWND]
    u.IsZoomed.restype = wintypes.BOOL
    u.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    u.ShowWindowAsync.restype = wintypes.BOOL
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, wintypes.UINT]
    u.SetWindowPos.restype = wintypes.BOOL
    u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    setter = u.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else u.SetWindowLongW
    setter.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    setter.restype = ctypes.c_ssize_t
    return windows, setter


def owned_window(recover=True):
    global _next_recovery_scan
    windows, _ = api()
    try:
        state=json.loads(STATE.read_text(encoding='utf-8'))
        if not isinstance(state,dict):state={}
    except (OSError,ValueError):
        state={}
    existing=window_from_state(windows,state)
    if existing or not recover:
        return existing
    if time.monotonic()<_next_recovery_scan:
        return None
    _next_recovery_scan=time.monotonic()+3
    all_windows = windows.enumerate()
    # A setup provider may hang after creating the window but before returning.
    # Recover only our uniquely marked helper, never an arbitrary GPT window.
    marked = [w for w in all_windows if w.exstyle & 0x80
              and w.hwnd != state.get('original_main_hwnd')
              and windows.user32.GetPropW(w.hwnd, MARKER) == MARKER_VALUE]
    if len(marked) == 1:
        helper = marked[0]
        mains = [w for w in all_windows if w.hwnd != helper.hwnd and w.visible
                 and w.class_name == 'Chrome_WidgetWin_1' and w.title == 'ChatGPT'
                 and not w.exstyle & (0x80 | 0x8)]
        save_state(helper, mains[0].hwnd if mains else None)
        invisible(helper)
        return helper
    return None


def window_from_state(windows,state):
    hwnd,pid=state.get('hwnd'),state.get('pid')
    user=windows.user32
    if (type(hwnd) is not int or type(pid) is not int
            or hwnd == state.get('original_main_hwnd') or not user.IsWindow(hwnd)):
        return None
    actual=wintypes.DWORD()
    user.GetWindowThreadProcessId(hwnd,ctypes.byref(actual))
    if actual.value!=pid or user.GetPropW(hwnd,MARKER)!=MARKER_VALUE:
        return None
    rect=wintypes.RECT()
    if not user.GetWindowRect(hwnd,ctypes.byref(rect)):
        return None
    return native.NativeWindow(hwnd,pid,'ChatGPT','Chrome_WidgetWin_1',bool(user.IsWindowVisible(hwnd)),
        windows.get_long(hwnd,-16),windows.get_long(hwnd,-20),
        (rect.left,rect.top,rect.right,rect.bottom),int(user.GetDpiForWindow(hwnd) or 96))


def save_state(window, main_hwnd):
    STATE.parent.mkdir(exist_ok=True)
    temporary = STATE.with_suffix('.tmp')
    temporary.write_text(json.dumps({'hwnd': window.hwnd, 'pid': window.pid,
                                    'original_main_hwnd': main_hwnd}), encoding='utf-8')
    os.replace(temporary, STATE)


def parked_position(window, user, to_right=False):
    left = user.GetSystemMetrics(76)
    width = max(1, window.rect[2] - window.rect[0])
    x = left + user.GetSystemMetrics(78) + 128 if to_right else left - width - 128
    return x, user.GetSystemMetrics(77)


def invisible(window, alpha=0, *, to_right=False):
    windows, setter = api()
    live = window_from_state(windows, {'hwnd': window.hwnd, 'pid': window.pid})
    if not live:
        raise ParkingError('ownership_changed')
    # Keep WS_VISIBLE for Chromium accessibility, while preventing painting/focus/taskbar.
    setter(window.hwnd, -20, (live.exstyle | PARKED_STYLES) & ~0x40000)
    if not windows.user32.SetLayeredWindowAttributes(window.hwnd, 0, alpha, 2):
        raise ParkingError('layered_style_failed', live) from ctypes.WinError(ctypes.get_last_error())
    user = windows.user32
    x, y = parked_position(live, user, to_right)
    # SWP_NOSENDCHANGING avoids application-side clamping during this move.
    flags = 0x0001 | 0x0010 | 0x0040 | 0x0400
    if not user.SetWindowPos(window.hwnd, wintypes.HWND(1), x, y, 0, 0, flags):
        raise ParkingError('position_failed', live) from ctypes.WinError(ctypes.get_last_error())


def parking_problem(user, window):
    if not window:
        return 'ownership_changed'
    if user.GetForegroundWindow() == window.hwnd:
        return 'helper_has_focus'
    if user.IsIconic(window.hwnd) or user.IsZoomed(window.hwnd):
        return 'minimized_or_maximized'
    left, top, right, bottom = window.rect
    if not window.visible or right <= left or bottom <= top:
        return 'invalid_window_rect'
    if window.exstyle & PARKED_STYLES != PARKED_STYLES or window.exstyle & 0x8:
        return 'window_styles_changed'
    if user.MonitorFromRect(ctypes.byref(wintypes.RECT(*window.rect)), 0):
        return 'overlaps_display'
    return None


def ensure_parked(window, alpha):
    """Check the marked HWND against actual monitors before enabling it."""
    windows, _ = api()
    user = windows.user32
    identity = {'hwnd': window.hwnd, 'pid': window.pid}
    moves = 0
    restore_requested = False
    deadline = time.monotonic() + .65
    while True:
        live = window_from_state(windows, identity)
        reason = parking_problem(user, live)
        if reason is None:
            if user.SetLayeredWindowAttributes(window.hwnd, 0, alpha, 2):
                return live
            raise ParkingError('layered_style_failed', live)
        if live is None or time.monotonic() >= deadline:
            raise ParkingError(reason, live)
        if reason == 'minimized_or_maximized' and not restore_requested:
            invisible(live)
            # SW_SHOWNOACTIVATE requests the normal window state without focus.
            if not user.ShowWindowAsync(live.hwnd, 4):
                raise ParkingError('restore_failed', live)
            restore_requested = True
        elif reason not in ('minimized_or_maximized', 'helper_has_focus') and moves < 3:
            invisible(live, to_right=moves == 2)
            moves += 1
        time.sleep(.045)


def invoke_background(control):
    auto = native.automation()
    for kind, method in ((auto.PatternId.InvokePattern, "Invoke"),
                         (auto.PatternId.TogglePattern, "Toggle"),
                         (auto.PatternId.SelectionItemPattern, "Select"),
                         (auto.PatternId.LegacyIAccessiblePattern, "DoDefaultAction")):
        pattern = control.GetPattern(kind)
        if pattern:
            getattr(pattern, method)(waitTime=0)
            return
    raise RuntimeError("后台控件不支持直接调用，已取消；不会移动鼠标或激活前台。")


def click_background(control, window):
    """Deliver pointer messages to the matched renderer without cursor/focus input."""
    from comtypes import COMError

    windows, _ = api()
    u = windows.user32
    identity = {'hwnd': window.hwnd, 'pid': window.pid}
    live = ensure_parked(window, alpha=1)
    try:
        bounds = control.BoundingRectangle
    except COMError as error:
        raise ParkingError('control_geometry_unavailable', live) from error
    x, y = (bounds.left + bounds.right) // 2, (bounds.top + bounds.bottom) // 2
    left, top, right, bottom = live.rect
    if bounds.right <= bounds.left or bounds.bottom <= bounds.top or not (left <= x < right and top <= y < bottom):
        raise ParkingError('control_outside_helper', live)
    candidates = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        name = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(hwnd, name, len(name))
        if name.value == "Chrome_RenderWidgetHostHWND":
            rect = wintypes.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(rect))
            if rect.left <= x < rect.right and rect.top <= y < rect.bottom:
                candidates.append(hwnd)
        return True
    u.EnumChildWindows.argtypes = [wintypes.HWND, callback_type, wintypes.LPARAM]
    u.EnumChildWindows(window.hwnd, callback_type(visit), 0)
    # Current Electron/Aura builds host input on Chrome_WidgetWin_1 itself
    # and expose only an Intermediate D3D Window as a child.
    if not candidates:
        candidates.append(window.hwnd)
    if len(candidates) != 1:
        raise RuntimeError("无法唯一定位后台按钮所在的渲染窗口。")
    receiver = candidates[0]
    point = wintypes.POINT(x, y)
    u.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    if not u.ScreenToClient(receiver, ctypes.byref(point)):
        raise ParkingError('renderer_changed', live)
    current = window_from_state(windows, identity)
    reason = parking_problem(u, current)
    if reason or current.rect != live.rect or current.dpi != live.dpi:
        raise ParkingError(reason or 'geometry_changed', current)
    u.IsChild.argtypes = [wintypes.HWND, wintypes.HWND]
    u.IsChild.restype = wintypes.BOOL
    if receiver != window.hwnd and not u.IsChild(window.hwnd, receiver):
        raise ParkingError('renderer_changed', current)
    position = (point.y & 0xffff) << 16 | (point.x & 0xffff)
    u.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
        wintypes.LPARAM, wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    u.SendMessageTimeoutW.restype = wintypes.LPARAM
    result = ctypes.c_size_t()
    try:
        for message, flags in ((0x0200, 0), (0x0201, 1), (0x0202, 0)):
            if not u.SendMessageTimeoutW(receiver, message, flags, position, 2, 1000, ctypes.byref(result)):
                raise RuntimeError("后台控件没有响应指针消息。")
    except Exception as error:
        # Never leave a provider with a synthetic button-down/capture after a
        # timeout. These messages target only this operation's renderer.
        try:
            if window_from_state(windows, identity) and (receiver == window.hwnd or u.IsChild(window.hwnd, receiver)):
                u.PostMessageW(receiver, 0x0202, 0, position)
                u.PostMessageW(receiver, 0x001f, 0, 0)
        except Exception:
            logging.exception('Could not release parked renderer input after timeout')
        # A timed-out message might already have been delivered.
        raise ParkingError('pointer_delivery_uncertain', current) from error


class LastInput(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('tick', wintypes.DWORD)]


class GuiThreadInfo(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('flags', wintypes.DWORD),
                ('active', wintypes.HWND), ('focus', wintypes.HWND), ('capture', wintypes.HWND),
                ('menu', wintypes.HWND), ('move_size', wintypes.HWND), ('caret', wintypes.HWND),
                ('caret_rect', wintypes.RECT)]


def input_tick(user):
    state = LastInput(ctypes.sizeof(LastInput), 0)
    user.GetLastInputInfo.argtypes = [ctypes.POINTER(LastInput)]
    return state.tick if user.GetLastInputInfo(ctypes.byref(state)) else None


def capture_setup_intent():
    windows, _ = api()
    user = windows.user32
    foreground = user.GetForegroundWindow()
    main = next((w for w in windows.enumerate() if w.hwnd == foreground and w.visible
                 and w.class_name == 'Chrome_WidgetWin_1' and w.title == 'ChatGPT'
                 and not w.exstyle & (0x80 | 0x8)), None)
    if not main or user.IsIconic(main.hwnd):
        return None
    tick = input_tick(user)
    session = windows.process_session(main.pid)
    if tick is None or not session:
        return None
    return {'hwnd': main.hwnd, 'pid': main.pid, 'session': session, 'input': tick,
            'captured': time.monotonic()}


def same_foreground(windows, intent):
    user = windows.user32
    if (not intent or user.GetForegroundWindow() != intent['hwnd']
            or windows.process_session(intent['pid']) != intent['session']):
        return False
    pid = wintypes.DWORD()
    user.GetWindowThreadProcessId(intent['hwnd'], ctypes.byref(pid))
    return pid.value == intent['pid']


def still_user_request(windows, intent):
    return same_foreground(windows, intent) and input_tick(windows.user32) == intent['input']


def file_pattern(root):
    from comtypes import COMError
    from uiautomation.uiautomation import _AutomationClient
    auto = native.automation()
    uia = _AutomationClient.instance().IUIAutomation
    condition = uia.CreatePropertyCondition(auto.PropertyId.AutomationIdProperty, 'application-menu-trigger-file-menu')
    try:
        control = auto.Control.CreateControlFromElement(root.Element.FindFirst(4, condition))
        return control.GetPattern(auto.PatternId.ExpandCollapsePattern) if control else None
    except COMError:
        return None  # The menu provider may be replaced during startup.


def return_original_focus(windows, intent, helper_hwnd):
    user = windows.user32
    if not helper_hwnd or helper_hwnd == intent['hwnd'] or user.GetForegroundWindow() != helper_hwnd:
        return
    if not window_from_state(windows, {'hwnd':helper_hwnd, 'pid':intent['pid']}):
        return
    if (not user.IsWindow(intent['hwnd']) or user.IsIconic(intent['hwnd'])
            or windows.process_session(intent['pid']) != intent['session']):
        return
    pid = wintypes.DWORD()
    user.GetWindowThreadProcessId(intent['hwnd'], ctypes.byref(pid))
    if (pid.value == intent['pid'] and user.GetForegroundWindow() == helper_hwnd
            and input_tick(user) == intent['input']):
        user.SetForegroundWindow(intent['hwnd'])


@contextmanager
def preserve_setup_focus(windows, helper, intent, *, left_main=None):
    if not intent or intent['pid'] != helper.pid or intent['hwnd'] == helper.hwnd:
        yield
        return
    stop = threading.Event()
    user = windows.user32

    def observe_focus():
        foreground = user.GetForegroundWindow()
        if left_main is not None and foreground and foreground not in (intent['hwnd'], helper.hwnd):
            if can_pause_for_foreground(windows, intent, foreground):
                return True
            left_main.set()
            return False
        return_original_focus(windows, intent, helper.hwnd)
        return True

    def watch_focus():
        while not stop.wait(.04):
            if left_main is None and input_tick(user) != intent['input']:
                return
            if not observe_focus():
                return

    watcher = threading.Thread(target=watch_focus, daemon=True)
    watcher.start()
    try:
        observe_focus()
        yield
    finally:
        stop.set()
        watcher.join(timeout=.2)
        observe_focus()


def main_window_idle(windows, intent):
    user = windows.user32
    thread_id = user.GetWindowThreadProcessId(intent['hwnd'], None)
    if not thread_id:
        return False
    info = GuiThreadInfo(size=ctypes.sizeof(GuiThreadInfo))
    user.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GuiThreadInfo)]
    user.GetGUIThreadInfo.restype = wintypes.BOOL
    # GUI_INMOVESIZE | GUI_INMENUMODE | GUI_SYSTEMMENUMODE | GUI_POPUPMENUMODE
    return (bool(user.GetGUIThreadInfo(thread_id, ctypes.byref(info)))
            and info.active == intent['hwnd'] and not info.flags & 0x1E and not info.capture)


def settle_helper_retry(windows, intent, left_main, *, on_foreground_wait=None):
    """Allow earlier input in the same window, then establish a strict quiet lease."""
    user = windows.user32
    now = time.monotonic()
    if left_main.is_set():
        logging.info('Helper retry skipped: foreground left the original Codex window')
        return None
    if not same_foreground(windows, intent):
        if not can_pause_for_foreground(windows, intent, user.GetForegroundWindow()):
            logging.info('Helper retry skipped: foreground left the original Codex window')
            return None
        try:
            wait_for_original_foreground(windows, intent, intent['input'], now,
                                         taskbar_deadline=min(now + 6, intent['captured'] + HELPER_RETRY_MAX_AGE),
                                         on_foreground_wait=on_foreground_wait)
        except RuntimeError:
            return None
        now = time.monotonic()
    deadline = min(now + RETRY_QUIET_BUDGET, intent['captured'] + HELPER_RETRY_MAX_AGE)
    previous_tick = None
    quiet_since = now
    while time.monotonic() < deadline:
        if left_main.is_set() or not same_foreground(windows, intent):
            logging.info('Helper retry skipped: foreground left the original Codex window')
            return None
        tick = input_tick(user)
        if tick is None:
            break
        now = time.monotonic()
        if not main_window_idle(windows, intent):
            quiet_since = now
        elif tick == intent['input'] or (tick == previous_tick and now - quiet_since >= RETRY_QUIET_SECONDS):
            settled = intent | {'input': tick}
            if still_user_request(windows, settled):
                logging.info('Helper retry authorized with original foreground and quiet input (input_changed=%s)',
                             tick != intent['input'])
                return settled
        elif tick != previous_tick:
            quiet_since = now
        previous_tick = tick
        time.sleep(.05)
    logging.info('Helper retry skipped: input remained active or the original request expired')
    return None


def cleanup_connection_menu():
    """Collapse only a menu opened for one F8, while input still belongs to it."""
    if not MENU_LEASE.is_file():
        return
    try:
        lease = json.loads(MENU_LEASE.read_text(encoding='utf-8'))
        windows, _ = api()
        if time.time() > lease['expires']:
            return
        return_original_focus(windows, lease, lease.get('helper'))
        if not still_user_request(windows, lease):
            return
        root = native.automation().ControlFromHandle(lease['hwnd'])
        pattern = file_pattern(root)
        if pattern and pattern.ExpandCollapseState == 1 and still_user_request(windows, lease):
            pattern.Collapse(waitTime=0)
    finally:
        # If the process is killed during Collapse, the supervisor sees and
        # attempts this lease once more, with the same ownership checks.
        MENU_LEASE.unlink(missing_ok=True)


def can_pause_for_foreground(windows, intent, hwnd):
    if not hwnd:
        return False
    user = windows.user32
    bridge_pid = intent.get('bridge_pid')
    if bridge_pid and user.GetPropW(hwnd, CONTROL_ROOM_WINDOW_PROPERTY) == bridge_pid:
        return True
    name = ctypes.create_unicode_buffer(128)
    if not user.GetClassNameW(hwnd, name, len(name)) or name.value not in TASKBAR_WINDOW_CLASSES:
        return False
    shell = user.GetShellWindow()
    if not shell:
        return False
    shell_pid, window_pid = wintypes.DWORD(), wintypes.DWORD()
    return (bool(user.GetWindowThreadProcessId(shell, ctypes.byref(shell_pid)))
            and bool(user.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid)))
            and shell_pid.value != 0 and shell_pid.value == window_pid.value)


def wait_for_original_foreground(windows, intent, expected_input, deadline, *,
                                 taskbar_deadline=None, on_foreground_wait=None):
    """Keep an accepted initial press pending while the taskbar is in front."""
    if same_foreground(windows, intent):
        return False
    user = windows.user32
    grace_end = min(deadline, time.monotonic() + FOREGROUND_GRACE_SECONDS)
    paused = False
    try:
        while True:
            now = time.monotonic()
            foreground = user.GetForegroundWindow()
            if paused and now >= taskbar_deadline:
                break
            if same_foreground(windows, intent):
                if paused and main_window_idle(windows, intent):
                    logging.info('Original Codex window resumed the pending F8')
                    return True
                if not paused:
                    if now < grace_end and input_tick(user) == expected_input:
                        logging.info('Original Codex foreground returned during connection')
                        return False
                    break
            elif (taskbar_deadline is not None and now < taskbar_deadline
                  and can_pause_for_foreground(windows, intent, foreground)):
                if not paused:
                    paused = True
                    logging.info('Pending F8 is waiting for the original Codex window (foreground=%s)', foreground)
                    if on_foreground_wait is not None:
                        on_foreground_wait(True)
            elif paused or now >= grace_end or (foreground and input_tick(user) != expected_input):
                if not (paused and not foreground):
                    break
            time.sleep(.04)
    finally:
        if paused and on_foreground_wait is not None:
            on_foreground_wait(False)
    foreground = user.GetForegroundWindow()
    foreground_pid = wintypes.DWORD()
    if foreground:
        user.GetWindowThreadProcessId(foreground, ctypes.byref(foreground_pid))
    logging.info('Connection stopped after foreground changed: expected_hwnd=%s foreground_hwnd=%s foreground_pid=%s new_input=%s',
                 intent['hwnd'], foreground, foreground_pid.value, input_tick(user) != expected_input)
    raise RuntimeError('前台窗口已变化，已取消本次连接。')


def wait_for_setup_menu(windows, root, intent, *, require_same_input=False,
                        taskbar_deadline=None, on_foreground_wait=None):
    """Wait under the original foreground window before opening the menu once."""
    from comtypes import COMError
    user = windows.user32
    deadline = time.monotonic() + 6
    if require_same_input:
        deadline = min(deadline, intent['captured'] + HELPER_RETRY_MAX_AGE)
    previous_tick = None
    quiet_since = time.monotonic()
    pattern = None
    trigger_vk = intent.get('trigger_vk')
    if trigger_vk:
        user.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user.GetAsyncKeyState.restype = ctypes.c_short
    while time.monotonic() < deadline:
        expected_input = intent['input'] if previous_tick is None else previous_tick
        waiting_since = time.monotonic()
        if wait_for_original_foreground(windows, intent, expected_input, deadline,
                                        taskbar_deadline=taskbar_deadline, on_foreground_wait=on_foreground_wait):
            deadline += time.monotonic() - waiting_since
            previous_tick = pattern = None
            quiet_since = time.monotonic()
        tick = input_tick(user)
        if tick is None:
            raise RuntimeError('无法确认当前输入状态。')
        if require_same_input and tick != intent['input']:
            raise RuntimeError('检测到后续输入，已取消重建辅助连接。')
        key_down = trigger_vk and user.GetAsyncKeyState(trigger_vk) & 0x8000
        if key_down or tick != previous_tick:
            previous_tick = tick
            quiet_since = time.monotonic()
        if pattern is None:
            pattern = file_pattern(root)
        if pattern is not None:
            try:
                menu_state = pattern.ExpandCollapseState
            except COMError:
                pattern = None
                time.sleep(.08)
                continue
            if menu_state != 0:
                raise RuntimeError('文件菜单正在使用，已取消本次连接。')
            if time.monotonic() - quiet_since >= .25:
                settled = intent | {'input': tick}
                if still_user_request(windows, settled):
                    return pattern, settled
        time.sleep(.08)
    if pattern is None:
        raise RuntimeError('Codex 文件菜单尚未就绪，已取消本次连接。')
    raise RuntimeError('输入持续变化，已取消本次连接。')


def provision(intent, *, retry=False, on_foreground_wait=None):
    started = time.perf_counter()
    windows, _ = api()
    user = windows.user32
    if time.monotonic() - intent['captured'] > (HELPER_RETRY_MAX_AGE if retry else 10):
        raise RuntimeError('首次连接时请在 Codex 前台按 F8。')
    if retry and not still_user_request(windows, intent):
        raise RuntimeError('原窗口或输入已变化，已取消重建辅助连接。')
    taskbar_deadline = None if retry else intent['captured'] + TASKBAR_WAIT_SECONDS
    wait_for_original_foreground(windows, intent, intent['input'], time.monotonic() + FOREGROUND_GRACE_SECONDS,
                                 taskbar_deadline=taskbar_deadline, on_foreground_wait=on_foreground_wait)
    root = native.automation().ControlFromHandle(intent['hwnd'])
    pattern, intent = wait_for_setup_menu(windows, root, intent, require_same_input=retry,
                                          taskbar_deadline=taskbar_deadline, on_foreground_wait=on_foreground_wait)
    input_ready = time.perf_counter()
    lease = intent | {'expires':time.time()+65}
    MENU_LEASE.write_text(json.dumps(lease), encoding='utf-8')
    found = []
    stop = threading.Event()

    def catch_window():
        while not stop.is_set():
            candidates = [window for window in windows.enumerate()
                          if window.pid == intent['pid'] and window.hwnd not in original and window.visible
                          and window.class_name == 'Chrome_WidgetWin_1' and window.title == 'ChatGPT'
                          and not window.exstyle & 0x88]
            if candidates:
                if len(candidates) == 1 and input_tick(user) == intent['input']:
                    window = candidates[0]
                    if not stop.is_set() and user.SetPropW(window.hwnd, MARKER, MARKER_VALUE):
                        temporary = MENU_LEASE.with_suffix('.tmp')
                        temporary.write_text(json.dumps(lease | {'helper':window.hwnd}), encoding='utf-8')
                        os.replace(temporary, MENU_LEASE)
                        save_state(window, intent['hwnd'])
                        invisible(window)
                        found.append(window)
                stop.set()
                return
            stop.wait(.025)

    watcher = None
    expansion_attempted = False
    try:
        wait_for_original_foreground(windows, intent, intent['input'], time.monotonic() + FOREGROUND_GRACE_SECONDS)
        if not still_user_request(windows, intent) or pattern.ExpandCollapseState != 0:
            raise RuntimeError('展开菜单前焦点、输入或菜单状态已变化。')
        expansion_attempted = True
        pattern.Expand(waitTime=0)
        menu = setup_control(root, 'new_window', 1.25)
        wait_for_original_foreground(windows, intent, intent['input'], time.monotonic() + FOREGROUND_GRACE_SECONDS)
        if menu is None:
            raise RuntimeError('本次未找到新窗口入口。')
        original = {w.hwnd for w in windows.enumerate()}
        if not still_user_request(windows, intent):
            raise RuntimeError('检测到后续输入，已取消本次连接。')
        watcher = threading.Thread(target=catch_window, daemon=True)
        watcher.start()
        menu_ready = time.perf_counter()
        invoke_background(menu)
        stop.wait(6)
        if not found:
            raise RuntimeError('Codex 未创建可确认的新窗口。可在需要时再按 F8。')
    finally:
        stop.set()
        if watcher:
            watcher.join(timeout=.4)
        if not found:
            if expansion_attempted:
                cleanup_connection_menu()
            else:
                MENU_LEASE.unlink(missing_ok=True)
    logging.info('Connection window: input_and_menu_ready_ms=%.0f new_window_entry_ms=%.0f new_window_parked_ms=%.0f',
                 (input_ready - started) * 1000, (menu_ready - input_ready) * 1000,
                 (time.perf_counter() - menu_ready) * 1000)
    return found[0], intent


@dataclass(frozen=True)
class PreparedCards:
    hwnd: int
    pid: int
    selected_id: str
    collected_at: float
    actions: dict


def prepared_result(helper, actions, target, capture_cards, reused):
    if target:
        return actions[target]
    if capture_cards:
        collected_at = time.monotonic()
        selected_id = selected_pet_id()
        if selected_id:
            return PreparedCards(helper.hwnd, helper.pid, selected_id, collected_at, actions)
        return None
    return {'prepared': True, 'hwnd': helper.hwnd, 'reused': reused}


def selected_pet_id():
    try:
        return native.preferences().get('selected-avatar-id')
    except (OSError, ValueError):
        return None


def finish_new_helper(helper, focus_intent, capture_cards, *, left_main=None):
    try:
        return finish_prepare(helper, allow_created_foreground=True, capture_cards=capture_cards,
                              focus_intent=focus_intent, left_main=left_main)
    finally:
        cleanup_connection_menu()


def prepare(intent=None, *, capture_cards=False, on_helper_retry=None, on_foreground_wait=None):
    helper = owned_window()
    if helper is not None and intent and intent.get('replace_helper'):
        windows, _ = api()
        if not still_user_request(windows, intent):
            root = native.automation().ControlFromHandle(intent['hwnd'])
            _, intent = wait_for_setup_menu(windows, root, intent)
        close()
        helper = owned_window()
        if helper is not None:
            raise RuntimeError('旧后台连接尚未退出，请稍后再按 F8。')
    if helper is None:
        if intent is None:
            raise RuntimeError('尚未连接。在 Codex 前台按 F8 可尝试一次。')
        source_pet_id = selected_pet_id()
        helper, focus_intent = provision(intent, on_foreground_wait=on_foreground_wait)
        left_main = threading.Event()
        try:
            return finish_new_helper(helper, focus_intent, capture_cards, left_main=left_main)
        except (SetupRouteUnavailable, ParkingError) as error:
            if isinstance(error, ParkingError) and error.details['reason'] not in STALE_COORDINATES:
                raise
            windows, _ = api()
            if not source_pet_id or selected_pet_id() != source_pet_id:
                logging.info('Helper retry skipped: the original pet selection changed or is unknown')
                raise
            retry_intent = settle_helper_retry(windows, focus_intent, left_main, on_foreground_wait=on_foreground_wait)
            if retry_intent is None:
                raise
            identity = {'hwnd': helper.hwnd, 'pid': focus_intent['pid'], 'original_main_hwnd': focus_intent['hwnd']}
            if not window_from_state(windows, identity) or not still_user_request(windows, retry_intent):
                logging.info('Unready helper left untouched: ownership or original request changed')
                raise
            close(helper)
            if (window_from_state(windows, identity) or owned_window(recover=False)
                    or not still_user_request(windows, retry_intent) or selected_pet_id() != source_pet_id):
                logging.info('Helper replacement stopped: helper still exists or original request changed')
                raise
            logging.info('Unready helper closed; rebuilding once within the original switch request (%s)', error.details)
            if on_helper_retry is not None:
                on_helper_retry()
            replacement, replacement_intent = provision(retry_intent, retry=True)
            result = finish_new_helper(replacement, replacement_intent, capture_cards)
            if selected_pet_id() != source_pet_id:
                raise RuntimeError('重建连接期间原生宠物已变化，已取消本次换装。')
            return result
    try:
        actions = msaa_controls.pet_actions(helper.hwnd, native.PET_NAMES)
    except RuntimeError as error:
        if ambiguous_cards(error):
            raise
        return finish_prepare(helper, capture_cards=capture_cards, focus_intent=intent)
    return prepared_result(helper, actions, None, capture_cards, reused=True)


def find_setup_route(root, keys, timeout=0):
    """Find the highest-priority available route in a single UIA snapshot."""
    from comtypes import COMError
    from uiautomation.uiautomation import _AutomationClient
    auto = native.automation()
    types = auto.ControlType
    menu_types = (types.MenuItemControl, types.ButtonControl)
    pet_types = (types.ButtonControl, types.TabItemControl, types.HyperlinkControl)
    rules = [(key, pet_types if key == 'pets' else menu_types, re.compile(ui_labels.pattern(key))) for key in keys]
    kinds = sorted({kind for _, allowed, _ in rules for kind in allowed})
    uia = _AutomationClient.instance().IUIAutomation
    condition = uia.CreatePropertyCondition(auto.PropertyId.ControlTypeProperty, kinds[0])
    for kind in kinds[1:]:
        condition = uia.CreateOrCondition(condition, uia.CreatePropertyCondition(auto.PropertyId.ControlTypeProperty, kind))
    cache = uia.CreateCacheRequest()
    cache.AddProperty(auto.PropertyId.NameProperty)
    cache.AddProperty(auto.PropertyId.ControlTypeProperty)
    deadline = time.monotonic() + timeout
    while True:
        try:
            nodes = root.Element.FindAllBuildCache(4, condition, cache)
            matches = {key: [] for key in keys}
            for index in range(nodes.Length):
                node = nodes.GetElement(index)
                name, kind = node.CachedName or '', node.CachedControlType
                for key, allowed, pattern in rules:
                    if kind in allowed and pattern.search(name):
                        matches[key].append(node)
            for key in keys:
                if len(matches[key]) > 1:
                    raise RuntimeError('后台导航入口不唯一：' + key)
                if matches[key]:
                    control = auto.Control.CreateControlFromElement(matches[key][0])
                    if control is not None:
                        return key, control
        except COMError:
            pass  # Chromium can replace a node while the new window loads.
        if time.monotonic() >= deadline:
            return None, None
        time.sleep(.08)


def setup_control(root, key, timeout=.2):
    return find_setup_route(root, (key,), timeout)[1]


def observe_setup_destination(helper, key, timeout):
    """Read from the same owned HWND, rebinding after renderer route changes."""
    from comtypes import COMError
    windows, _ = api()
    identity = {'hwnd': helper.hwnd, 'pid': helper.pid}
    auto = native.automation()
    deadline = time.monotonic() + timeout
    while True:
        if not window_from_state(windows, identity):
            raise ParkingError('ownership_changed')
        try:
            root = auto.ControlFromHandle(helper.hwnd)
            control = setup_control(root, key, 0) if root is not None else None
        except COMError:
            control = None
        if control is not None or time.monotonic() >= deadline:
            return control
        time.sleep(.15)


STALE_COORDINATES = frozenset(('control_geometry_unavailable', 'control_outside_helper',
                               'geometry_changed', 'renderer_changed'))


def refresh_setup_control(helper, key):
    live = ensure_parked(helper, alpha=1)
    return setup_control(native.automation().ControlFromHandle(live.hwnd), key, .5)


def click_setup_control(control, helper, key):
    try:
        click_background(control, helper)
    except ParkingError as error:
        reason = error.details['reason']
        if reason not in STALE_COORDINATES:
            raise
        refreshed = refresh_setup_control(helper, key)
        if refreshed is None:
            raise
        logging.info('Connection navigation: refreshed %s after %s', key, reason)
        click_background(refreshed, helper)
        return refreshed
    return control


def setup_action(control, helper, key):
    """Prefer the observed node's native MSAA action on the parked settings window."""
    from comtypes import COMError
    label = re.compile(ui_labels.pattern(key))
    try:
        legacy = control.GetPattern(native.automation().PatternId.LegacyIAccessiblePattern)
        if legacy and legacy.Role in msaa_controls.ACTION_ROLES and legacy.DefaultAction and label.search(legacy.Name or ''):
            accessible = legacy.GetIAccessible()
            if accessible:
                return accessible, legacy.ChildId
    except (COMError, OSError, AttributeError):
        pass
    return msaa_controls.semantic_action(helper.hwnd, label)


def navigate_settings(control, helper, destination):
    """Open Settings, then wait for its Pets entry to bind on the new route."""
    started = time.perf_counter()
    for method in ('UIA', 'MSAA'):
        ensure_parked(helper, alpha=1)
        try:
            if method == 'UIA':
                invoke_background(control)
            else:
                msaa_controls.execute(setup_action(control, helper, 'settings'))
            wait = 3
        except Exception:
            logging.debug('Settings %s action unavailable', method, exc_info=True)
            wait = .6
        next_control = destination(wait)
        if next_control is not None:
            logging.info('Connection navigation: settings via %s in %.0f ms',
                         method, (time.perf_counter() - started) * 1000)
            return next_control
        control = refresh_setup_control(helper, 'settings')
        next_control = destination(0)
        if next_control is not None:
            return next_control
        if control is None:
            # The menu entry normally disappears when Settings opens.
            # Give the destination time to load without invoking the old menu.
            logging.info('Connection navigation: settings menu gone; waiting for pet settings')
            break
    else:
        try:
            click_setup_control(control, helper, 'settings')
        except ParkingError as error:
            if error.details['reason'] not in STALE_COORDINATES:
                raise
            logging.info('Connection navigation: settings coordinates unavailable; waiting for pet settings')

    next_control = destination(4)
    if next_control is None:
        raise SetupRouteUnavailable('pets')
    logging.info('Connection navigation: pet settings appeared after %.0f ms',
                 (time.perf_counter() - started) * 1000)
    return next_control


def navigate_setup(control, helper, key, destination):
    """Navigate on the parked window and return the observed destination."""
    from comtypes import COMError
    if key == 'settings':
        return navigate_settings(control, helper, destination)
    started = time.perf_counter()
    ensure_parked(helper, alpha=1)
    parked_attempted = False
    if key == 'profile':
        expand = control.GetPattern(native.automation().PatternId.ExpandCollapsePattern)
        if expand:
            try:
                if expand.ExpandCollapseState == 0:
                    expand.Expand(waitTime=0)
                next_control = destination(.75)
                if next_control is None and expand.ExpandCollapseState == 1:
                    next_control = destination(2.25)
                    if next_control is None:
                        raise RuntimeError('后台个人资料菜单已打开，设置入口尚未出现。')
                if next_control is not None:
                    logging.info('Connection navigation: profile expanded in %.0f ms',
                                 (time.perf_counter() - started) * 1000)
                    return next_control
            except (COMError, OSError):
                logging.debug('Profile expansion unavailable on owned helper', exc_info=True)
                expand = None
        if not expand or expand.ExpandCollapseState == 0:
            try:
                clicked_control = click_setup_control(control, helper, key)
            except ParkingError as error:
                if error.details['reason'] not in STALE_COORDINATES:
                    raise
                next_control = destination(.2)
                if next_control is not None:
                    return next_control
                fresh_control = refresh_setup_control(helper, key)
                if fresh_control is None:
                    raise
                control = fresh_control
                parked_attempted = True
                logging.info('Connection navigation: profile coordinates remained stale; trying semantic actions')
            except (COMError, OSError, RuntimeError) as error:
                logging.info('Connection navigation: parked profile entry unavailable (%s)', error)
            else:
                parked_attempted = True
                next_control = destination(1)
                if next_control is None:
                    # Once a pointer was delivered, only a menu still proven
                    # collapsed can safely receive another (semantic) action.
                    try:
                        current_expand = clicked_control.GetPattern(native.automation().PatternId.ExpandCollapsePattern)
                        collapsed = current_expand and current_expand.ExpandCollapseState == 0
                    except (COMError, OSError):
                        collapsed = False
                    if collapsed:
                        control = clicked_control
                    else:
                        next_control = destination(2)
                        if next_control is None:
                            raise RuntimeError('后台个人资料菜单没有响应。')
                if next_control is not None:
                    logging.info('Connection navigation: profile via parked window in %.0f ms',
                                 (time.perf_counter() - started) * 1000)
                    return next_control
    ensure_parked(helper, alpha=1)
    for method in ('MSAA', 'UIA'):
        try:
            if method == 'UIA':
                invoke_background(control)
            else:
                msaa_controls.execute(setup_action(control, helper, key))
            break
        except Exception:
            logging.debug('Setup navigation %s unavailable: %s', method, key, exc_info=True)
    else:
        if parked_attempted:
            raise RuntimeError('后台个人资料菜单没有响应。')
        click_setup_control(control, helper, key)
        method = 'parked window'
    next_control = destination(3)
    # Some providers advertise an action which is a no-op. Do not double-toggle
    # an already-open menu; re-observe the destination before sending messages.
    if next_control is None and not parked_attempted and method != 'parked window':
        logging.info('Connection navigation: %s %s did not reach the destination in %.0f ms',
                     key, method, (time.perf_counter() - started) * 1000)
        click_setup_control(control, helper, key)
        method = 'parked window fallback'
        next_control = destination(3)
    if next_control is None:
        raise RuntimeError('后台导航没有响应：' + key)
    logging.info('Connection navigation: %s via %s in %.0f ms', key, method, (time.perf_counter() - started) * 1000)
    return next_control


def ambiguous_cards(error):
    return isinstance(error, msaa_controls.PetControlsError) and (
        error.details['duplicates'] or error.details['traversal_limited'])


def wait_for_pet_actions(hwnd, seconds):
    deadline = time.monotonic() + seconds
    while True:
        try:
            return msaa_controls.pet_actions(hwnd, native.PET_NAMES)
        except RuntimeError as error:
            if ambiguous_cards(error) or time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


def finish_prepare(helper, target=None, allow_created_foreground=False, *, capture_cards=False,
                   focus_intent=None, left_main=None):
    windows, _ = api()
    user = windows.user32
    identity = {'hwnd': helper.hwnd, 'pid': helper.pid}
    user.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    prepared = False
    if focus_intent is None:
        focus_intent = capture_setup_intent()
    try:
        with preserve_setup_focus(windows, helper, focus_intent, left_main=left_main):
            # Alpha-zero Chromium pages can stop publishing accessibility updates.
            # Apply alpha 1 and enable input only after off-screen verification.
            helper = ensure_parked(helper, alpha=1)
            prepared = True
            user.EnableWindow(helper.hwnd, True)
            return _finish_prepare(helper, target, fresh_helper=allow_created_foreground, capture_cards=capture_cards)
    finally:
        live = window_from_state(windows, identity) if prepared else None
        if live:
            try:
                if parking_problem(user, live):
                    invisible(live)
                else:
                    user.SetLayeredWindowAttributes(live.hwnd, 0, 0, 2)
            except (OSError, ParkingError):
                logging.exception('Could not conceal helper while finishing setup')
            finally:
                if window_from_state(windows, identity):
                    user.EnableWindow(live.hwnd, False)


def _finish_prepare(helper, target=None, fresh_helper=False, *, capture_cards=False):
    from comtypes import COMError
    r = native.automation().ControlFromHandle(helper.hwnd)
    # New windows may asynchronously restore the settings route. Wait for a
    # usable route rather than treating its temporary blank tree as menu failure.
    started = time.monotonic()
    deadline = started + (16 if fresh_helper else 10)
    refresh_at = started + 8 if fresh_helper else deadline
    root_refreshed = False
    # While a new renderer loads, probe its route often and leave more time
    # between expensive whole-tree scans. Keep the existing path for a reused window.
    card_scan_interval = 2.4 if fresh_helper else CARD_SCAN_INTERVAL
    next_card_scan = started
    uia_seconds = card_seconds = 0
    uia_scans = card_scans = 0
    actions = None

    def probe_route():
        nonlocal uia_seconds, uia_scans
        scan_started = time.monotonic()
        try:
            return find_setup_route(r, ('pets', 'settings', 'profile')) if r is not None else (None, None)
        finally:
            uia_seconds += time.monotonic() - scan_started
            uia_scans += 1

    while True:
        if fresh_helper and not root_refreshed and time.monotonic() >= refresh_at:
            root_refreshed = True
            try:
                refreshed = native.automation().ControlFromHandle(helper.hwnd)
                if refreshed is not None:
                    r = refreshed
                    logging.info('Refreshed the accessibility root of the same helper')
            except COMError:
                logging.debug('The helper accessibility root is still unavailable', exc_info=True)
        # A repaired window may already have valid MSAA cards. Probe them
        # before trying to navigate away from the existing page.
        route, control = probe_route() if fresh_helper or card_scans else (None, None)
        # A new window that already exposes navigation can go straight to it.
        # If it restores Pets or only exposes MSAA, retain the full card check.
        if fresh_helper and route in ('settings', 'profile'):
            break
        now = time.monotonic()
        if control is not None or now >= next_card_scan or now >= deadline:
            try:
                actions = msaa_controls.pet_actions(helper.hwnd, native.PET_NAMES)
            except RuntimeError as error:
                if ambiguous_cards(error):
                    raise
            finally:
                scan_finished = time.monotonic()
                card_seconds += scan_finished - now
                card_scans += 1
                next_card_scan = scan_finished + card_scan_interval
            if actions is not None:
                break
        if not uia_scans:
            route, control = probe_route()
        if control is not None or time.monotonic() >= deadline:
            break
        time.sleep(.15)
    logging.info('Connection route search: result=%s elapsed=%.0f ms, UIA %.0f ms (%d), MSAA %.0f ms (%d)',
                 'pet_cards' if actions is not None else route or 'unavailable', (time.monotonic() - started) * 1000,
                 uia_seconds * 1000, uia_scans, card_seconds * 1000, card_scans)
    if actions is not None:
        return prepared_result(helper, actions, target, capture_cards, reused=True)
    if control is None:
        raise SetupRouteUnavailable()
    if route == 'profile':
        control = navigate_setup(control, helper, 'profile', lambda timeout: setup_control(r, 'settings', timeout))
        route = 'settings'
    if route == 'settings':
        control = navigate_setup(control, helper, 'settings',
                                 lambda timeout: observe_setup_destination(helper, 'pets', timeout))
    section = control
    pet_page_started = time.monotonic()
    used_uia = False
    ensure_parked(helper, alpha=1)
    try:
        msaa_controls.execute(setup_action(section, helper, 'pets'))
    except Exception:
        invoke_background(section)
        used_uia = True
    try:
        # Opening the section and receiving the pet list are asynchronous.
        # Give it time to fill before retrying the navigation.
        actions = wait_for_pet_actions(helper.hwnd, 4)
    except RuntimeError as error:
        if ambiguous_cards(error):
            raise
        section = setup_control(r, 'pets')
        if section is None:
            raise
        actions = None
        if not used_uia:
            ensure_parked(helper, alpha=1)
            try:
                invoke_background(section)
                actions = wait_for_pet_actions(helper.hwnd, 2)
            except (RuntimeError, COMError) as retry_error:
                if ambiguous_cards(retry_error):
                    raise
        if actions is None:
            section = setup_control(r, 'pets')
            if section is None:
                raise
            logging.info('Connection navigation: retrying the pets tab on the parked window')
            click_setup_control(section, helper, 'pets')
            actions = wait_for_pet_actions(helper.hwnd, 5)
    logging.info('Connection navigation: pet cards ready in %.0f ms', (time.monotonic() - pet_page_started) * 1000)
    return prepared_result(helper, actions, target, capture_cards, reused=False)


class BackgroundSelection:
    def __init__(self, windows):
        self.windows = windows
        self.window = owned_window()
        if not self.window:
            raise RuntimeError("后台设置窗口未就绪。请先重新启动 F8 切换器完成准备。")
        self.reused_cards = None

    def prepare(self, target, repair=True, reuse_only=False, *, prepared_cards=None):
        self.repaired = False
        self.reused_cards = None
        if (prepared_cards is not None
                and (prepared_cards.hwnd, prepared_cards.pid) == (self.window.hwnd, self.window.pid)
                and time.monotonic() - prepared_cards.collected_at <= PREPARED_CARDS_MAX_AGE
                and native.preferences().get('selected-avatar-id') == prepared_cards.selected_id
                and msaa_controls.pet_actions_are_current(prepared_cards.actions, native.PET_NAMES)):
            logging.info('Reused the verified pet cards from the current switch request')
            self.reused_cards = prepared_cards.actions
            return prepared_cards.actions[target]
        try:
            return msaa_controls.pet_actions(self.window.hwnd, native.PET_NAMES)[target]
        except RuntimeError as error:
            if ambiguous_cards(error):
                raise
            if not repair:
                if isinstance(error, msaa_controls.PetControlsError):
                    raise
                raise RuntimeError('后台宠物页面失效，后台将重新准备。') from error
            # No native selection has happened yet: rebuilding here cannot
            # repeat a toggle which may already have taken effect.
            logging.warning('Pet controls stale; repairing helper before selection')
            if reuse_only:
                # This attempt occurs before the first CG frame and repairs
                # only the helper already owned by this request.
                existing = owned_window()
                if not existing or (existing.hwnd, existing.pid) != (self.window.hwnd, self.window.pid):
                    raise RuntimeError('辅助窗口已变更，后台将重新连接。') from error
                action = finish_prepare(existing, target)
                self.repaired = True
                return action
            prepare()
            window = owned_window()
            if window is None:
                raise RuntimeError('后台设置窗口恢复失败，未执行原生切换。')
            self.window = window
            self.repaired = True
            return msaa_controls.pet_actions(window.hwnd, native.PET_NAMES)[target]

    def select(self, target, card, before_action=None):
        user = self.windows.user32
        user.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
        # Some Chromium providers silently ignore MSAA actions when the parent
        # HWND is disabled. Enable only the verified, click-through parked helper.
        windows, _ = api()
        hwnd = self.window.hwnd
        identity = {'hwnd': hwnd, 'pid': self.window.pid}
        ensure_parked(self.window, alpha=0)
        previous_id = native.preferences().get('selected-avatar-id')
        try:
            user.EnableWindow(hwnd, True)
            if self.reused_cards and not msaa_controls.pet_actions_are_current(self.reused_cards, native.PET_NAMES):
                raise RuntimeError('准备好的宠物卡片已变化，请重新按一次快捷键。')
            if before_action:
                before_action()
            live = window_from_state(windows, identity)
            reason = parking_problem(user, live)
            if reason:
                raise ParkingError(reason, live)
            msaa_controls.execute(card)
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                if native.selected_form(refresh=False) == target:
                    return
                if native.preferences().get('selected-avatar-id') != previous_id:
                    if native.reconcile_selected(target) == target:
                        return
                time.sleep(0.08)
            raise RuntimeError("原生宠物选择没有得到确认，请在诊断中查看本次切换结果。")
        finally:
            if window_from_state(windows, identity):
                user.EnableWindow(hwnd, False)

    def restore(self):
        release_helper_focus()


def release_helper_focus(helper=None):
    """Keep only the owned helper off screen; never activate a user window."""
    windows, _ = api()
    if helper is None:
        helper = owned_window(recover=False)
    if helper and parking_problem(windows.user32, helper) not in (None, 'helper_has_focus'):
        invisible(helper)


def close(window=None):
    if window is None:
        window = owned_window()
    if window:
        windows, _ = api()
        if not window_from_state(windows, {'hwnd': window.hwnd, 'pid': window.pid}):
            return
        windows.user32.PostMessageW(window.hwnd, 0x0010, 0, 0)
        deadline = time.monotonic() + 2
        while windows.user32.IsWindow(window.hwnd) and time.monotonic() < deadline:
            time.sleep(0.05)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "status", "close", "cleanup-menu"))
    args = parser.parse_args()
    action = args.action
    native.dpi_awareness()
    if action == "cleanup-menu":
        import sys
        sys.coinit_flags = 0
        sys.stdout.reconfigure(encoding="utf-8")
        auto = native.automation()
        with auto.UIAutomationInitializerInThread():
            try:
                cleanup_connection_menu()
                print(json.dumps({"cleaned": True}))
            except Exception as error:
                print(json.dumps({"error": str(error)}, ensure_ascii=False))
                return 1
    elif action == "prepare":
        print(json.dumps(prepare(), ensure_ascii=True))
    elif action == "status":
        window = owned_window()
        print(json.dumps({"prepared": window is not None, "hwnd": window.hwnd if window else None}))
    else:
        close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
