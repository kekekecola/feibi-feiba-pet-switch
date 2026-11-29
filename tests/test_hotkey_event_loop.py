from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import native_bridge as bridge


class HotkeyEventLoopTests(unittest.TestCase):
    def test_native_queues_wake_service_before_the_file_timer(self):
        loop = bridge.ServiceLoop()
        waiting = threading.Event()
        handled = threading.Event()
        wait = loop.condition.wait

        def wait_for_work(timeout=None):
            waiting.set()
            return wait(timeout)

        def handle_press(action):
            handled.set()
            loop.destroy()

        with patch.object(bridge, 'FILE_POLL_INTERVAL_MS', 5000), \
             patch.object(bridge.Bridge, 'update') as update, \
             patch.object(bridge.Bridge, 'request', side_effect=handle_press) as request, \
             patch.object(bridge.Bridge, 'poll') as file_poll, \
             patch.object(bridge.Bridge, 'refresh_connection'), \
             patch.object(bridge.settings, 'load', return_value={'hotkey': 'F8', 'memory_saving': False}), \
             patch.object(bridge.settings, 'last_good', return_value='F8'), \
             patch.object(bridge.settings, 'remember_good') as remember, \
             patch.object(bridge.GlobalF8, 'install'), \
             patch.object(bridge.tray.Tray, 'start'), \
             patch.object(loop.condition, 'wait', side_effect=wait_for_work):
            service = bridge.Bridge(loop)
            service_thread = threading.Thread(target=loop.mainloop, daemon=True)
            service_thread.start()
            try:
                self.assertTrue(waiting.wait(1))
                service.hotkey.notifications.put({'hotkey': 'F9', 'hotkey_registered': True})
                service.hotkey.events.put('toggle')
                self.assertTrue(handled.wait(1))
                update.assert_called_with(hotkey='F9', hotkey_registered=True)
                remember.assert_called_once_with('F9')
                request.assert_called_once_with('toggle')
                file_poll.assert_not_called()
            finally:
                loop.destroy()
                service_thread.join(1)
            self.assertFalse(service_thread.is_alive())

    def test_file_poll_processes_commands_without_waiting_for_hotkeys(self):
        service = bridge.Bridge.__new__(bridge.Bridge)
        service.closing = False
        service.request_meta = {}
        service.request = Mock()
        service.dispatch_pending_switch = Mock()
        command_id = 'a' * 32
        with tempfile.TemporaryDirectory() as folder, patch.object(bridge, 'RUNTIME', Path(folder)):
            path = Path(folder) / 'bridge-commands' / (command_id + '.json')
            now = time.time()
            bridge.write_json(path, {'command_id': command_id, 'action': 'toggle',
                                     'issued_at': now, 'expires_at': now + 5})
            service._poll_once()
            self.assertFalse(path.exists())
        service.request.assert_called_once_with('toggle', command_id)
        service.dispatch_pending_switch.assert_called_once_with()

    def test_tray_actions_cease_on_shutdown_and_file_poll_finishes_close(self):
        service = bridge.Bridge.__new__(bridge.Bridge)
        service.closing = False
        service.busy = True
        service.state = {'running': True}
        service.hotkey = SimpleNamespace(notifications=queue.SimpleQueue())
        service.hotkey_events = queue.SimpleQueue()
        service.utility = Mock()
        service.close = Mock()
        service.request = Mock(side_effect=lambda _: setattr(service, 'closing', True))
        for action in ('controlroom', 'quit', 'controlroom'):
            service.hotkey_events.put(action)
        service._poll_events()
        service.utility.assert_called_once_with('controlroom')
        service.request.assert_called_once_with('quit')
        service._poll_once()
        service.close.assert_not_called()
        service.busy = False
        service._poll_once()
        service.close.assert_called_once_with()
