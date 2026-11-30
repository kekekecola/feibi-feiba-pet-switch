"""F8 operates the existing GPT pet, with a temporary alpha CG overlay."""
from __future__ import annotations

import argparse
import heapq
import ctypes
from dataclasses import dataclass
import json
import logging
import os
import queue
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

import control
import native_uia as native
import background_uia as background
from request_lifecycle import valid_command, claim
import recovery_journal
import isolated_calls
import maintenance
import tray
import visibility_guard
import cg_ipc

APP_DIR = Path(__file__).resolve().parent
from paths import RUNTIME, VERSION
STATUS = RUNTIME / "bridge-status.json"
SHUTDOWN_ACTIONS = {"quit", "quit-for-update"}
ACTIONS = {"toggle", "take-off", "put-on"} | SHUTDOWN_ACTIONS
PENDING_RESTORE = []
SWITCH_QUEUE_SECONDS = 12
MEMORY_IDLE_SECONDS = 300
FILE_POLL_INTERVAL_MS = 120
COLD_CONNECTION_TIMEOUT_SECONDS = 48


@dataclass(frozen=True)
class PendingSwitch:
    action: str
    command_id: str | None
    selected_id: str
    deadline: float


def trace_focus(stage):
    logging.info("FOCUS %s %s", stage, native.Windows().user32.GetForegroundWindow())


class ServiceLoop:
    """Timer loop without a GUI window or a keyboard-focus target."""
    def __init__(self):
        self.condition = threading.Condition()
        self.callbacks = []
        self.serial = 0
        self.running = True

    def after(self, milliseconds, callback):
        with self.condition:
            if self.running:
                self.serial += 1
                heapq.heappush(self.callbacks, (time.monotonic() + milliseconds / 1000, self.serial, callback))
                self.condition.notify()

    def destroy(self):
        with self.condition:
            self.running = False
            self.condition.notify()

    def mainloop(self):
        while True:
            with self.condition:
                while self.running:
                    if not self.callbacks:
                        self.condition.wait()
                        continue
                    delay = self.callbacks[0][0] - time.monotonic()
                    if delay <= 0:
                        break
                    self.condition.wait(timeout=delay)
                if not self.running:
                    return
                _, _, callback = heapq.heappop(self.callbacks)
            try:
                callback()
            except Exception:
                logging.exception("Service callback failed; keeping hotkey service alive")


class WakeQueue(queue.Queue):
    """Schedule the consumer as soon as a native thread enqueues an event."""

    def __init__(self, wake):
        super().__init__()
        self.wake = wake

    def put(self, item, block=True, timeout=None):
        super().put(item, block, timeout)
        self.wake()


from hotkeys import GlobalF8
import settings

def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(12):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 11:
                raise
            time.sleep(0.01 * (attempt + 1))


def start_cg():
    return subprocess.Popen([str(Path(sys.executable).with_name("pythonw.exe")), str(APP_DIR / "player.py")],
                            cwd=APP_DIR, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)


def ensure_cg(allow_start=True, prestarted=False):
    state = control.status()
    if not state.get("running"):
        if not allow_start:
            raise RuntimeError("CG 辅助层未就绪，请重新启动 F8 切换器。当前画面保持不变。")
        if not prestarted:
            start_cg()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            state = control.status()
            if state.get("running"):
                break
            time.sleep(0.1)
    if not state.get("running") or state.get("preview"):
        raise RuntimeError("CG 辅助层未就绪，或旧的独立预览仍在运行。")


def cg_visible():
    state = control.status()
    if state.get("preview"):
        return False
    if state.get("hwnd"):
        user = native.Windows().user32
        return bool(user.IsWindow(state['hwnd']) and user.IsWindowVisible(state['hwnd']))
    return bool(state.get('visible'))


def hide_cg():
    state = control.status()
    if state.get("preview"):
        return
    try:
        if state.get("running"):
            cg_ipc.Ticket("hide", recipient_pid=state.get("pid")).communicate(timeout=3)
    except Exception:
        logging.exception("CG did not accept normal hide")
    windows = native.Windows()
    hwnd = state.get("hwnd")
    if hwnd and windows.user32.IsWindow(hwnd) and windows.user32.IsWindowVisible(hwnd):
        from ctypes import wintypes
        user = windows.user32
        user.GetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        user.GetPropW.restype = wintypes.HANDLE
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == state.get("pid") and user.GetPropW(hwnd, "FeibiHatCGOverlay") == 0x46484347:
            kernel = windows.kernel32
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            handle = kernel.OpenProcess(0x1001, False, pid.value)
            if handle:
                try:
                    kernel.TerminateProcess(handle, 1)
                finally:
                    kernel.CloseHandle(handle)
                deadline = time.monotonic() + 2
                while user.IsWindow(hwnd) and time.monotonic() < deadline:
                    time.sleep(0.04)
        if user.IsWindow(hwnd) and user.IsWindowVisible(hwnd):
            raise RuntimeError("CG 未撤回；保持原生 pet 隐藏以避免重复显示。")
    elif not hwnd and state.get("visible"):
        raise RuntimeError("无法确认 CG 已撤回。")


def stop_cg():
    state = control.status()
    if state.get("running") and not state.get("preview"):
        pid = state.get("pid")
        ticket = cg_ipc.Ticket("quit", recipient_pid=pid)
        ticket.communicate(timeout=3)
        if ticket.returncode != 0:
            raise RuntimeError("CG 播放器未确认退出。")
        deadline = time.monotonic() + 2
        while control.process_alive(pid):
            if time.monotonic() >= deadline:
                raise TimeoutError("等待 CG 播放器退出超时。")
            time.sleep(.05)


def client_close_check(pid, session):
    windows = native.Windows()
    missing_since = None

    def closed():
        nonlocal missing_since
        if windows.process_session(pid) != session:
            return True
        if windows.has_primary_window(pid):
            missing_since = None
            return False
        now = time.monotonic()
        if missing_since is None:
            missing_since = now
        return now - missing_since >= 1

    return closed


def recover_native_visibility():
    for recovery in PENDING_RESTORE[:]:
        windows, overlay, stop = recovery
        if cg_visible():
            continue
        stop.set()
        if windows.user32.IsWindow(overlay.hwnd):
            from ctypes import wintypes
            pid = wintypes.DWORD()
            windows.user32.GetWindowThreadProcessId(overlay.hwnd, ctypes.byref(pid))
            if pid.value == overlay.pid:
                windows.user32.ShowWindow(overlay.hwnd, 4)
        PENDING_RESTORE.remove(recovery)


def confirm_playback(playback, conflict):
    if conflict.is_set() or not playback.is_visible() or not cg_visible():
        raise RuntimeError('本次CG已撤回或未显示，已取消原生选择。')


def transition(action, report, *, prepared_cards=None):
    started = time.perf_counter()
    report(stage='native_window')
    source = native.selected_form(refresh=False)
    if source is None:
        source = native.reconcile_selected()
    if source is None:
        raise RuntimeError("无法唯一识别当前宠物，请检查 pet-roles.json 的名称和描述。")
    target = {"take-off": "feiba", "put-on": "feibi"}.get(action)
    if action == "toggle":
        target = "feiba" if source == "feibi" else "feibi"
    windows = native.Windows()
    overlay, bounds = native.find_overlay(windows)
    overlay_ms = round((time.perf_counter() - started) * 1000, 1)
    trace_focus("overlay-found")
    if source == target:
        return {"form": source, "selected_id": native.PET_IDS[source],
                "native_switch_confirmed": True, "native_visible": True, "cg_visible": False,
                "background_selection": True}
    selector = background.BackgroundSelection(windows)
    original_foreground = windows.user32.GetForegroundWindow()
    stop_guard = threading.Event()
    visibility_conflict = threading.Event()
    guard = None
    playback = None
    hidden = False
    journal_started = False
    original_size = native.preferences().get("avatar-overlay-mascot-width-px", 112)
    try:
        report(phase="preparing", stage="pet_cards", form=source, target_form=target)
        ensure_cg(allow_start=False)
        # Validate the fresh settings tree before hiding the original pet.
        card = selector.prepare(target, reuse_only=True, prepared_cards=prepared_cards)
        card_ms = round((time.perf_counter()-started)*1000,1)
        trace_focus('card-ready')
        if native.selected_form(refresh=False) != source or not windows.user32.IsWindowVisible(overlay.hwnd):
            raise RuntimeError('准备期间原生窗口或形态改变，已取消选择。')
        # The ImageControl bounds are the actual native sprite cell in physical pixels.
        dpi = overlay.dpi
        native_width = bounds[2] - bounds[0]
        scale = native_width / 192
        x = round(bounds[0] - 48 * scale)
        y = round(bounds[1] - 40 * scale)
        recovery_journal.begin(overlay)
        journal_started = True
        hidden = True

        def keep_native_hidden():
            visibility_guard.run(windows.user32, overlay.hwnd, stop_guard, visibility_conflict, hide_cg)

        guard = threading.Thread(target=keep_native_hidden, daemon=True)
        report(phase="selecting_native", stage="first_frame", form=source, target_form=target, cg_position=[x, y], native_image_rect=list(bounds),
               dpi=dpi, native_pet_size_px=original_size, native_visible=True)
        cg_action = "play-take-off" if target == "feiba" else "play-put-on"
        playback = cg_ipc.Ticket(cg_action, hold=True, await_native=True, x=x, y=y, dpi=dpi, native_width=native_width,
                                 native_handoff=control.read_json(recovery_journal.JOURNAL))
        deadline = time.monotonic() + 5
        while not (playback.is_visible() and cg_visible()):
            if visibility_conflict.is_set():
                raise RuntimeError('客户端反复显示原生窗口，已中止过渡以避免频闪。')
            if playback.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("CG 未开始显示，原生选择已取消。")
            time.sleep(0.01)
        first_cg_at = time.perf_counter()
        first_cg_ms = round((first_cg_at - started) * 1000, 1)
        guard.start()
        report(phase="selecting_native", stage="native_selection", form=source, target_form=target, native_visible=False, cg_visible=True)
        trace_focus("cg-visible")
        user = recovery_journal.api()
        def check_before_action():
            confirm_playback(playback, visibility_conflict)
            identity = control.read_json(recovery_journal.JOURNAL)
            if not identity or user.GetPropW(overlay.hwnd, recovery_journal.PROPERTY) != identity.get('nonce'):
                raise RuntimeError('原生窗口身份改变，已取消选择。')
            if native.selected_form(refresh=False) != source:
                raise RuntimeError('准备期间原生形态改变，已取消选择。')
        selector.select(target, card, before_action=check_before_action)
        confirm_playback(playback, visibility_conflict)
        trace_focus("native-selected")
        commit = cg_ipc.Ticket("confirm-native", playback_id=playback.command_id)
        commit.communicate(timeout=2)
        if commit.returncode != 0:
            raise RuntimeError('无法继续播放本次已确认的过渡。')
        report(phase="transition", stage="animation", form=source, target_form=target, native_visible=False, cg_visible=True)
        output, error = playback.communicate(timeout=10)
        if playback.returncode != 0:
            raise RuntimeError("CG 播放失败：" + (error or output).decode("utf-8", "replace")[-300:])
        acknowledgement = json.loads(output.decode("utf-8"))
        trace_focus("cg-completed")
        if acknowledgement.get("result") != "completed":
            raise RuntimeError("CG 未正常完成。")
        if native.selected_form(refresh=False) != target:
            raise RuntimeError("播放后原生宠物选择不匹配。")
        report(phase="restoring", stage="native_display", form=target)
    finally:
        # Cleanup order prevents a second visible pet, including on failed selection.
        try:
            trace_focus("before-restore")
            selector.restore()
            trace_focus("after-restore")
        except Exception:
            logging.exception("Could not restore the previous main view/focus")
        if playback is not None or journal_started:
            restore_after_playback(playback, windows, overlay, stop_guard, guard, hidden, journal_started, report)
    displayed = native.confirm_visible_overlay(windows, overlay, source, target)
    if cg_visible() or native.selected_form(refresh=False) != target:
        raise RuntimeError("过渡后的原生显示恢复检查失败。")
    return {"form": target, "selected_id": native.PET_IDS[target],
            "native_switch_confirmed": True, "native_visible": True,
            "native_overlay_form": displayed, "cg_visible": False, "native_pet_size_px": original_size,
            "native_image_rect": list(bounds), "dpi": dpi,
            "timings_ms": dict(overlay=overlay_ms, prepared=card_ms, first_cg=first_cg_ms, total=round((time.perf_counter()-started)*1000, 1)),
            "foreground_before": original_foreground,
            "foreground_after": windows.user32.GetForegroundWindow(),
            "background_selection": True, "first_cg_at": first_cg_at}


def restore_after_playback(playback, windows, overlay, stop_guard, guard, hidden, journal_started, report):
    cg_hidden = False
    try:
        # Stop the visibility guard before the visual handoff. Withdraw
        # the owned CG and restore native immediately, before waiting for IPC.
        if cg_ipc.hide_now():
            stop_guard.set()
            if guard and guard.ident is not None:
                guard.join(timeout=.2)
            if journal_started:
                recovery_journal.recover(cg_visible())
                journal_started = False
                hidden = False
        hide_cg()
        cg_hidden = True
    finally:
        if cg_hidden:
            stop_guard.set()
            if guard and guard.ident is not None:
                guard.join(timeout=1)
        elif hidden:
            PENDING_RESTORE.append((windows, overlay, stop_guard))
        if journal_started and cg_hidden:
            recovery_journal.recover(False)
        report(cg_visible=cg_visible(),
               native_visible=bool(windows.user32.IsWindowVisible(overlay.hwnd)))
        if playback and playback.poll() is None:
            playback.terminate()
            try:
                playback.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                playback.terminate()


class Bridge:
    def __init__(self, root):
        self.root = root
        self.lock = threading.RLock()
        self.busy = False
        self.closing = False
        self.pending_request = None
        self.pool = isolated_calls.WarmWorker([str(Path(sys.executable).with_name('python.exe')), str(APP_DIR / 'native_bridge.py'), '--worker-server'])
        self.request_meta = {}
        self.room_processes = []
        self.room_open_nonce = None
        self.next_manual_reconnect = 0
        self.next_health_check = 0
        self.connection_pid = None
        self.main_missing_since = None
        self.next_maintenance = 0
        self.last_activity = time.monotonic()
        self.state = {"running": True, "pid": os.getpid(), "phase": "starting",
                      "connection_state": "starting", "pending_switch": False,
                      "native_bridge_configured": True, "native_switch_confirmed": False,
                      "background_selection": True,
                      "hotkey": "F8", "hotkey_registered": False, "cg_visible": False}
        def wake_events():
            root.after(0, self._poll_events)

        self.hotkey_events = WakeQueue(wake_events)
        try:
            config = settings.load()
            desired_hotkey = config['hotkey']
            self.state['memory_saving'] = config['memory_saving']
            settings_error = None
        except (OSError, ValueError) as error:
            desired_hotkey, settings_error = 'F8', str(error)
            self.state['memory_saving'] = False
        self.hotkey = GlobalF8(self.hotkey_events, desired_hotkey, settings.last_good(),
                               notifications=WakeQueue(wake_events))
        self.settings_stamp = None
        self.progress_path = None
        self.tray = tray.Tray(self.hotkey_events)
        self.tray.start()
        self.hotkey.install()
        self.update(hotkey_registered=self.hotkey.registered, hotkey=self.hotkey.active, hotkey_error=self.hotkey.error, settings_error=settings_error, version=VERSION)
        root.after(FILE_POLL_INTERVAL_MS, self.poll)
        root.after(1000, self.heartbeat)
        root.after(50, self.refresh_connection)

    def update(self, **changes):
        with self.lock:
            self.state.update(changes)
            self.state['switch_ready'] = tray.pet_ready(self.state) and self.state.get('phase') == 'idle'
            if getattr(self, "tray", None):
                self.state["tray_registered"] = self.tray.registered
                self.state["tray_icon_custom"] = self.tray.icon_loaded
                self.state["tray_error"] = self.tray.error
                self.tray.update(self.state)
            self.state["updated_at"] = time.time()
            write_json(STATUS, self.state)

    def utility(self, action):
        if action == 'logs':
            os.startfile(str(RUNTIME))
            return
        if action == 'help':
            import webbrowser
            webbrowser.open('https://github.com/kekekecola/feibi-feiba-pet-switch#readme')
            return
        if action == 'update':
            import webbrowser
            webbrowser.open('https://github.com/kekekecola/feibi-feiba-pet-switch/releases/latest')
            return
        page = {'settings':'hotkeys','diagnose':'diagnostics'}.get(action)
        self.open_room(page)

    def open_room(self,page=None,retry=False):
        if not retry:
            self.room_open_nonce = uuid.uuid4().hex
            write_json(RUNTIME/'control-room-request.json', dict(nonce=self.room_open_nonce, page=page))
        nonce = self.room_open_nonce
        self.room_processes=[p for p in self.room_processes if p.poll() is None]
        if not self.room_processes:
            command=[str(Path(sys.executable).with_name('pythonw.exe')),str(APP_DIR/'control_room.py'),'--bridge-request']
            if page:command+=['--page',page]
            self.room_processes.append(subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW))
        user=ctypes.WinDLL('user32')
        for process in self.room_processes:
            user.AllowSetForegroundWindow(process.pid)
        # Tk, fonts and the scaled artwork must initialize before the first
        # visible heartbeat. Poll without interrupting an in-flight cold start.
        deadline = time.monotonic() + 10
        self.root.after(350, lambda: self.verify_room(nonce, page, retry, deadline))

    def verify_room(self,nonce,page,retried,deadline):
        if self.closing or nonce!=self.room_open_nonce:
            return
        state=control.read_json(RUNTIME/'control-room-heartbeat.json')
        if state.get('nonce') == nonce and (
                state.get('closed_by_user') or
                (state.get('visible') and time.time() - state.get('updated_at', 0) < 3)):
            self.update(control_room_error=None)
            return
        if time.monotonic() < deadline:
            self.root.after(350, lambda: self.verify_room(nonce, page, retried, deadline))
            return
        latest = control.read_json(RUNTIME/'control-room-request.json').get('nonce')
        if latest and latest != nonce:
            return  # A newer direct open owns the window now.
        logging.warning('Control room did not acknowledge visible wake: %s',state)
        if not retried:
            self.close_room()
            self.open_room(page,True)
        else:
            self.update(control_room_error='控制室未能显示，请查看control-room.log')

    def close_room(self):
        for process in self.room_processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=3)

    def request(self, action, command_id=None):
        if action in SHUTDOWN_ACTIONS:
            source = 'control_quit' if command_id else 'tray_exit'
            managed_home = os.environ.get('FEIBI_SWITCH_HOME')
            self.keep_helper_on_exit = bool(action == 'quit-for-update' and managed_home
                                            and (Path(managed_home) / 'pending-update.json').is_file())
            if self.keep_helper_on_exit:
                source = 'program_update'
            logging.info('Shutdown requested: source=%s command_id=%s', source, command_id)
            self.update(shutdown_source=source)
            self.closing = True
            self.quit_command = command_id
            if not self.busy:
                self.close()
            return
        with self.lock:
            if self.closing or self.pending_request:
                self.ack(command_id, 'ignored_busy', '当前过渡尚未结束。')
                return
            if self.busy:
                if self.state.get('phase') in ('reconnecting', 'releasing_helper'):
                    self.queue_switch(action, command_id)
                else:
                    self.ack(command_id, 'ignored_busy', '当前过渡尚未结束。')
                return
            intent = None
            helper = background.owned_window(recover=False)
            if helper and not native.Windows().has_primary_window(helper.pid, exclude=helper.hwnd):
                message = 'Codex 主窗口已关闭，请打开 Codex 后按快捷键。'
                self.ack(command_id, 'cancelled', message)
                return
            last_error = self.state.get('error') or ''
            details = self.state.get('control_details') or {}
            replace = helper and (details.get('kind') == 'helper_parking' or last_error.startswith(
                ('后台导航没有响应', '后台个人资料菜单', '辅助 GPT 窗口尚未加载完成', '只允许操作已停放的后台设置控件')))
            if not helper or replace:
                if time.monotonic() < self.next_manual_reconnect:
                    self.ack(command_id, 'ignored_busy', '请稍等后再按 F8。')
                    return
                intent = background.capture_setup_intent()
                if intent is None:
                    message = '还未连接。请切回 Codex，在前台按一次快捷键。'
                    self.update(pending_switch_notice=message)
                    self.ack(command_id, 'cancelled', message)
                    return
                self.next_manual_reconnect = time.monotonic() + 3
                intent['replace_helper'] = bool(replace)
                intent['trigger_vk'] = settings.parse_hotkey(self.state.get('hotkey', 'F8'))[2]
            self.connection_pid = intent.get('pid') if intent else helper.pid
            self.busy = True
            self.update(phase='connecting_on_press' if intent else 'preparing',
                        native_switch_confirmed=False, pending_switch_notice=None, error=None, stage=None)
        threading.Thread(target=self.worker, args=(action, command_id, intent), daemon=True).start()

    def queue_switch(self, action, command_id):
        now = time.monotonic()
        try:
            selected_id = native.preferences().get('selected-avatar-id')
        except (OSError, ValueError):
            selected_id = None
        if selected_id:
            wait = 25 if self.state.get('connection_state') in ('sleeping', 'releasing_helper') else SWITCH_QUEUE_SECONDS
            self.pending_request = PendingSwitch(action, command_id, selected_id, now + wait)
            self.update(pending_switch=True, pending_switch_notice=None)
        else:
            message = '请先在 Codex 显示一只已绑定的宠物，再按快捷键。'
            self.update(pending_switch_notice=message)
            self.ack(command_id, 'cancelled', message)

    def cancel_pending_switch(self, message):
        pending = self.pending_request
        if pending is not None:
            self.pending_request = None
            self.update(pending_switch=False, pending_switch_notice=message)
            self.ack(pending.command_id, 'cancelled', message)

    def dispatch_pending_switch(self):
        with self.lock:
            pending = self.pending_request
            if pending is None or self.closing:
                return
            if time.monotonic() >= pending.deadline:
                self.cancel_pending_switch('等待连接超时，就绪后可再按一次快捷键。')
                return
            if self.busy or self.state.get('connection_state') != 'ready':
                return
            try:
                selected_id = native.preferences().get('selected-avatar-id')
            except (OSError, ValueError):
                selected_id = None
            if selected_id != pending.selected_id or not tray.pet_ready(self.state):
                self.cancel_pending_switch('等待期间宠物选择有变化，请重新按快捷键。')
                return
            self.pending_request = None
            self.update(pending_switch=False, pending_switch_notice=None)
            action = pending.action
            if action == 'toggle':
                action = 'take-off' if self.state['form'] == 'feibi' else 'put-on'
            self.request(action, pending.command_id)

    def worker(self, action, command_id, intent=None):
        started_player = None
        host_closed = False
        try:
            # COM calls cannot reliably be cancelled in a Python thread. Keep
            # both discovery and invocation outside the long-lived hotkey host.
            if action and command_id and not claim(RUNTIME / "bridge-decisions", self.request_meta[command_id]):
                self.update(phase="idle", target_form=None)
                self.ack(command_id, "cancelled", "请求已过期或取消，未执行切换。")
                return
            token = uuid.uuid4().hex
            progress_path = RUNTIME / ('progress-' + token + '.json')
            self.progress_path = progress_path
            worker_started = time.perf_counter()
            host_pid = intent.get('pid') if intent else self.connection_pid
            cancelled = None
            if host_pid:
                session = intent.get('session') if intent else native.Windows().process_session(host_pid)
                if not session:
                    raise isolated_calls.ClientClosed('Codex 进程已退出，已结束本次切换。')
                cancelled = client_close_check(host_pid, session)
            if intent and not control.status().get('running'):
                try:
                    started_player = start_cg()
                except OSError:
                    logging.warning('Could not start CG alongside the helper setup; worker will retry', exc_info=True)
            timeout = COLD_CONNECTION_TIMEOUT_SECONDS if intent else (35 if not action else 22)
            result = self.pool.run(action, token, timeout=timeout,
                                   intent=intent, cg_prestarted=started_player is not None, cancelled=cancelled)
            if action:
                result['worker_total_ms'] = round((time.perf_counter()-worker_started)*1000, 1)
                first_cg_at = result.pop('first_cg_at', None)
                result['worker_first_cg_ms'] = round((first_cg_at - worker_started) * 1000, 1) if first_cg_at else None
                result['last_switch_failure'] = None
                if intent:
                    logging.info('First connection foreground: requested=%s completed=%s',
                                 intent['hwnd'], native.Windows().user32.GetForegroundWindow())
            self.progress_path = None
            self.update(phase="idle", connection_state="ready", target_form=None, error=None,
                        control_details=None, stage=None, **result)
            self.connection_pid = host_pid
            self.next_health_check = 0
            self.ack(command_id, "completed", "原生智能伙伴已切换。")
            logging.info("Native transition completed: %s", result)
        except Exception as error:
            host_closed = isinstance(error, isolated_calls.ClientClosed)
            if host_closed:
                logging.info('Switch cancelled after Codex closed: %s', error)
            else:
                logging.exception("Native transition failed")
            failure = {}
            progress = control.read_json(self.progress_path) if self.progress_path else {}
            stage = progress.get('stage') or progress.get('phase') or ('preparing' if action else 'background_page')
            if action:
                failure['last_switch_failure'] = dict(stage=stage,
                    target=progress.get('target_form'), message=str(error),
                    details=getattr(error, 'details', None))
            # A killed COM worker cannot run its finally block. Its durable
            # journal belongs to that worker; withdraw CG before restoring native.
            try:
                hide_cg()
            except Exception:
                logging.exception('CG hide failed during worker recovery')
            if started_player is not None and started_player.poll() is None:
                try:
                    started_player.terminate()
                    started_player.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    logging.exception('Could not stop the player started for the failed request')
            try:
                recovery_journal.recover(cg_visible())
                background.release_helper_focus()
                if (intent and background.MENU_LEASE.is_file() and not host_closed
                        and background.same_foreground(native.Windows(), intent)):
                    isolated_calls.run([str(Path(sys.executable).with_name('python.exe')),
                                        str(APP_DIR / 'background_uia.py'), 'cleanup-menu'], timeout=5)
            except Exception:
                logging.exception('Isolated worker recovery failed; heartbeat will retry')
            self.next_health_check = 0
            if host_closed:
                self.ack(command_id, 'cancelled', str(error))
                return
            try:
                current_form = native.selected_form(refresh=False)
            except (OSError, ValueError):
                current_form = None
            self.update(phase="error", stage=stage, connection_state="disconnected", target_form=None, error=str(error),
                        native_switch_confirmed=False,
                        control_details=getattr(error,"details",None), form=current_form,
                        native_visible=None, cg_visible=cg_visible(), **failure)
            self.ack(command_id, "failed", str(error))
            if not action:
                with self.lock:
                    self.cancel_pending_switch('后台连接未完成，详情见诊断。')
        finally:
            path = self.progress_path
            self.progress_path = None
            try:
                if path:
                    path.unlink(missing_ok=True)
                if 'progress_path' in locals():
                    progress_path.unlink(missing_ok=True)
            except OSError:
                logging.exception('Progress file cleanup deferred')
            with self.lock:
                self.busy = False
                self.last_activity = time.monotonic()

    def maybe_release_idle_helper(self):
        if (self.closing or self.busy or not self.state.get('memory_saving') or self.state.get('connection_state') != 'ready'
                or self.pending_request or recovery_journal.JOURNAL.exists()
                or time.monotonic() - self.last_activity < MEMORY_IDLE_SECONDS):
            return False
        self.busy = True
        self.update(phase='releasing_helper', connection_state='releasing_helper')
        threading.Thread(target=self.release_idle_helper, daemon=True).start()
        return True

    def release_idle_helper(self):
        try:
            # Keep the existing connection, and only release the prewarmed worker.
            self.pool.close()
            self.update(phase='sleeping', connection_state='sleeping', memory_saving_error=None)
        except Exception as error:
            logging.exception('Idle helper could not be released')
            self.update(phase='idle', connection_state='ready', memory_saving_error=str(error))
        finally:
            with self.lock:
                self.last_activity = time.monotonic()
                self.busy = False

    def refresh_connection(self):
        """Observe idle state without navigating or starting any worker."""
        now = time.monotonic()
        if self.closing or self.busy or now < self.next_health_check:
            return
        self.next_health_check = now + (1 if self.connection_pid else 3)
        windows = native.Windows()
        helper = background.owned_window(recover=False)
        host_pid = helper.pid if helper else self.connection_pid
        has_main = windows.has_primary_window(host_pid, exclude=helper.hwnd if helper else None)
        if helper and has_main:
            self.connection_pid = helper.pid
            self.main_missing_since = None
            background.release_helper_focus(helper)
            if self.state.get('phase') not in ('idle', 'sleeping', 'error', 'standby'):
                self.update(phase='standby', connection_state='standby', native_switch_confirmed=False, error=None)
            return

        player = control.status()
        owns_resources = bool(helper or self.connection_pid or self.pool.process
                              or (player.get('running') and not player.get('preview')))
        if owns_resources:
            if self.main_missing_since is None:
                self.main_missing_since = now
                self.next_health_check = now + 1
                return
            if now - self.main_missing_since < 1:
                return
            self.busy = True
            self.update(phase='disconnecting', connection_state='disconnecting', native_switch_confirmed=False)
            threading.Thread(target=self.release_connection, args=(helper,), daemon=True).start()
            return

        self.main_missing_since = None
        if has_main and self.state.get('phase') == 'error':
            return
        phase = 'awaiting_helper' if has_main else 'waiting_gpt'
        if self.state.get('phase') != phase:
            self.update(phase=phase, connection_state=phase, native_switch_confirmed=False, error=None)

    def release_connection(self, helper):
        cleanup_error = None
        try:
            self.cancel_pending_switch('Codex 连接已关闭，排队请求已取消。')
            self.pool.close()
            try:
                stop_cg()
            except (OSError, RuntimeError, TimeoutError):
                logging.exception('CG quit failed while releasing the connection')
                hide_cg()
            recovery_journal.recover(cg_visible())
            recover_native_visibility()
            if helper and not native.Windows().has_primary_window(helper.pid, exclude=helper.hwnd):
                background.close(helper)
            logging.info('Released native connection after client window or helper closed')
        except Exception as error:
            cleanup_error = str(error)
            logging.exception('Could not fully release the native connection')
        finally:
            with self.lock:
                self.connection_pid = None
                self.main_missing_since = None
                self.next_health_check = time.monotonic() + 1
                self.busy = False
                self.update(phase='waiting_gpt', connection_state='waiting_gpt', native_switch_confirmed=False,
                            cg_visible=False, native_visible=None, stage=None, target_form=None, pending_switch_notice=None,
                            worker_first_cg_ms=None, worker_total_ms=None, error=cleanup_error)

    def ack(self, command_id, result, message):
        if command_id:
            write_json(RUNTIME / "bridge-acks" / (command_id + ".json"),
                       {"command_id": command_id, "result": result, "message": message,
                        "status": self.state.copy()})
            self.request_meta.pop(command_id, None)

    def poll(self):
        try:
            self._poll_once()
        except Exception:
            logging.exception("Command polling failed; will retry")
        finally:
            if self.state.get("running", True):
                self.root.after(FILE_POLL_INTERVAL_MS, self.poll)

    def _poll_events(self):
        if self.closing or not self.state.get("running", True):
            return
        # Apply a changed binding before handling a press from that binding.
        while not self.hotkey.notifications.empty():
            notification = self.hotkey.notifications.get_nowait()
            try:
                self.update(**notification)
                if notification.get('hotkey_registered') and not notification.get('hotkey_error'):
                    settings.remember_good(notification['hotkey'])
            except OSError:
                logging.exception("Could not persist hotkey binding status")
        while not self.closing and self.state.get("running", True):
            try:
                item = self.hotkey_events.get_nowait()
            except queue.Empty:
                return
            if isinstance(item, str) and item in ("controlroom", "diagnose", "settings", "update", "logs", "help"):
                self.utility(item)
                continue
            if isinstance(item, tuple):
                self.request(*item)
            else:
                self.request(item)

    def _poll_once(self):
        if self.closing:
            if not self.busy:
                self.close()
            return
        folder = RUNTIME / "bridge-commands"
        for path in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime):
            command = control.read_json(path)
            if (RUNTIME / "bridge-acks" / path.name).exists():
                path.unlink(missing_ok=True)
                continue
            if valid_command(command, path.stem, ACTIONS):
                self.request_meta[path.stem] = command
                if command['action'] in SHUTDOWN_ACTIONS and not claim(RUNTIME / 'bridge-decisions', command):
                    self.ack(path.stem, 'cancelled', '退出请求已取消或过期。')
                else:
                    self.request(command["action"], path.stem)
            elif len(path.stem) == 32 and all(c in '0123456789abcdef' for c in path.stem):
                self.ack(path.stem, 'failed', '无效命令数据，未执行。')
            path.unlink(missing_ok=True)
            if self.closing:
                return
        self.dispatch_pending_switch()

    def heartbeat(self):
        if not self.closing:
            try:
                stamp = settings.SETTINGS.stat().st_mtime_ns if settings.SETTINGS.exists() else 0
                if stamp != self.settings_stamp:
                    try:
                        config = settings.load()
                        self.hotkey.rebind(config['hotkey'])
                        if config['memory_saving'] != self.state.get('memory_saving'):
                            self.last_activity = time.monotonic()
                        self.update(settings_error=None, memory_saving=config['memory_saving'], memory_saving_error=None)
                        self.settings_stamp = stamp
                    except (OSError, ValueError) as error:
                        self.update(settings_error=str(error))
                if not self.busy:
                    if time.monotonic() >= self.next_maintenance:
                        active = set(self.request_meta)
                        if self.pending_request and self.pending_request.command_id:
                            active.add(self.pending_request.command_id)
                        maintenance.cleanup(RUNTIME, active)
                        self.next_maintenance = time.monotonic() + 3600
                    if recovery_journal.JOURNAL.exists():
                        hide_cg()
                        recovery_journal.recover(cg_visible())
                    recover_native_visibility()
                    try:
                        prefs = native.preferences()
                        selected_id = prefs.get("selected-avatar-id")
                        roles = native.pet_registry.load()
                        form = next((form for form, role in roles.items() if role.get('id') == selected_id), None)
                        self.update(form=form, selected_id=selected_id,
                                    native_pet_size_px=prefs.get("avatar-overlay-mascot-width-px", 112))
                    except (OSError, ValueError):
                        self.update(form=None, selected_id=None)
                    if not self.maybe_release_idle_helper():
                        self.refresh_connection()
                else:
                    with self.lock:
                        if self.progress_path and self.state.get('phase') != 'idle':
                            path = self.progress_path
                            progress = control.read_json(path)
                            if self.progress_path == path and progress.get('token') == path.stem.removeprefix('progress-'):
                                keys = ('phase','stage','form','target_form','native_visible','cg_visible')
                                self.update(**{key:progress[key] for key in keys if key in progress})
                        self.update()
            except Exception:
                logging.exception("Heartbeat read failed; will retry")
            finally:
                self.root.after(1000, self.heartbeat)

    def close(self):
        try:
            finish_helper = background.release_helper_focus if getattr(self, 'keep_helper_on_exit', False) else background.close
            for cleanup in (self.close_room, self.tray.close, self.hotkey.close, self.pool.close, hide_cg, recover_native_visibility, finish_helper):
                try:
                    cleanup()
                except Exception:
                    logging.exception("Shutdown cleanup failed")
            try:
                stop_cg()
            except Exception:
                logging.exception("CG quit did not complete")
            self.cancel_pending_switch("联动已关闭，排队请求已取消。")
            self.update(running=False, phase="stopped", hotkey_registered=False)
            self.ack(getattr(self, "quit_command", None), "completed", "F8 原生切换器已退出。")
        finally:
            self.root.destroy()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker-server", action="store_true")
    parser.add_argument("--once", choices=("toggle", "take-off", "put-on"))
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--progress-token")
    args = parser.parse_args()
    if args.progress_token and (len(args.progress_token) != 32 or any(c not in "0123456789abcdef" for c in args.progress_token)):
        parser.error("Invalid progress token")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    native.dpi_awareness()
    if args.worker_server:
        # UIA's persistent client must use MTA, not an idle STA with no UI pump.
        sys.coinit_flags = 0
        sys.stdout.reconfigure(encoding='utf-8')
        maintenance.configure_logging(RUNTIME, worker=True)
        auto = native.automation()
        with auto.UIAutomationInitializerInThread():
            print(json.dumps({'ready':True}),flush=True)
            for line in sys.stdin:
                request = json.loads(line)
                action, token = request.get('action'), request.get('token')
                if action not in (None,'toggle','take-off','put-on') or not isinstance(token,str) or len(token)!=32 or any(c not in '0123456789abcdef' for c in token):
                    return 1
                try:
                    def report(**data):
                        path = RUNTIME / ('progress-'+token+'.json')
                        write_json(path, control.read_json(path) | data | {'token':token})
                    setup_started = time.perf_counter()
                    prepared_cards = None
                    if action is None or request.get('intent') or not background.owned_window():
                        report(stage='background_page')
                        prepared_cards = background.prepare(intent=request.get('intent') if action else None,
                                                            capture_cards=bool(action),
                                                            on_helper_retry=lambda: report(stage='background_page_retry'))
                    page_ready = time.perf_counter()
                    if not action:
                        report(stage='cg_player')
                    ensure_cg(prestarted=request.get('cg_prestarted', False))
                    if request.get('intent'):
                        logging.info('First connection: background_page_ms=%.0f cg_ready_ms=%.0f',
                                     (page_ready - setup_started) * 1000, (time.perf_counter() - page_ready) * 1000)
                    result = (transition(action, report, prepared_cards=prepared_cards) if action
                              else {'form': native.selected_form(refresh=False)})
                    print(json.dumps(dict(job=request['job'],result=result),ensure_ascii=False),flush=True)
                except Exception as error:
                    logging.exception('Warm worker request failed')
                    print(json.dumps(dict(job=request['job'],error=str(error),control_details=getattr(error,'details',None)),ensure_ascii=False),flush=True)
                    return 1
        return 0
    if args.once or args.prepare_only:
        maintenance.configure_logging(RUNTIME, worker=True)
        if sys.stdout:
            sys.stdout.reconfigure(encoding="utf-8")
        try:
            auto = native.automation()
            with auto.UIAutomationInitializerInThread():
                prepared_cards = None
                if not args.once or not background.owned_window():
                    prepared_cards = background.prepare(capture_cards=bool(args.once))
                ensure_cg()
                def report(**data):
                    logging.info('phase %s', data)
                    if args.progress_token:
                        write_json(RUNTIME / ('progress-' + args.progress_token + '.json'), dict(token=args.progress_token, **data))
                result = transition(args.once, report, prepared_cards=prepared_cards) if args.once else {}
            print(json.dumps(result, ensure_ascii=False))
            return 0
        except Exception as error:
            logging.exception("One-shot failed")
            print(json.dumps({"error": str(error), "control_details": getattr(error,"details",None)}, ensure_ascii=False))
            return 1
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateMutexW(None, False, "Local\\FeibiNativeHatBridge_F8_v1")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:
        kernel.CloseHandle(handle)
        return 0
    root = None
    maintenance.configure_logging(RUNTIME)
    try:
        root = ServiceLoop()
        bridge = Bridge(root)
        root.mainloop()
    except Exception as error:
        logging.exception("Bridge startup failed")
        background.close()
        write_json(STATUS, {"running": False, "pid": os.getpid(), "phase": "error",
                           "hotkey_registered": False, "error": str(error), "updated_at": time.time()})
        return 1
    finally:
        kernel.CloseHandle(handle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
