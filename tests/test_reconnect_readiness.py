from pathlib import Path
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import native_bridge as bridge
import tray


class ReconnectReadinessTests(unittest.TestCase):
    def service(self):
        service = bridge.Bridge.__new__(bridge.Bridge)
        service.lock = threading.RLock()
        service.root = Mock()
        service.busy = False
        service.closing = False
        service.pending_request = None
        service.next_manual_reconnect = 0
        service.next_health_check = 0
        service.connection_pid = None
        service.main_missing_since = None
        service.last_activity = 0
        service.pool = Mock()
        service.pool.process = None
        service.state = dict(running=True, form='feiba', phase='error',
                             connection_state='disconnected', hotkey_registered=True)
        service.update = Mock(side_effect=service.state.update)
        service.ack = Mock()
        return service

    def test_registered_hotkey_while_connecting_is_not_reported_ready(self):
        state = self.service().state
        self.assertFalse(tray.pet_ready(state))
        self.assertEqual(tray.status_label(state | {'phase':'reconnecting'}), '正在连接')
        self.assertEqual(tray.status_label(state | {'phase':'idle','connection_state':'ready'}), '可以切换')

    def test_no_automatic_worker_at_start_or_after_restoring_without_helper(self):
        service = self.service()
        service.state['phase'] = 'starting'
        windows = Mock()
        windows.has_primary_window.return_value = True
        with patch.object(bridge.native, 'Windows', return_value=windows), \
             patch.object(bridge.background, 'owned_window', return_value=None) as owned, \
             patch.object(bridge.control, 'status', return_value={}), \
             patch.object(bridge.threading, 'Thread') as thread:
            service.refresh_connection()
            self.assertEqual(service.state['connection_state'], 'awaiting_helper')
            service.next_health_check=0
            service.refresh_connection()
            self.assertEqual(service.state['connection_state'], 'awaiting_helper')
            thread.assert_not_called()
            self.assertTrue(all(call.kwargs == {'recover': False} for call in owned.call_args_list))
            windows.user32.SetForegroundWindow.assert_not_called()

    def test_explicit_press_starts_only_one_connection_attempt(self):
        service = self.service()
        intent = {'hwnd': 11}
        with patch.object(bridge.time, 'monotonic', return_value=5), \
             patch.object(bridge.background, 'owned_window', return_value=None), \
             patch.object(bridge.background, 'capture_setup_intent', return_value=intent) as capture, \
             patch.object(bridge.threading, 'Thread') as thread:
            service.request('toggle')
            service.request('toggle')
            capture.assert_called_once()
            thread.assert_called_once_with(target=service.worker, args=('toggle', None, intent), daemon=True)
            thread.return_value.start.assert_called_once()
            self.assertTrue(service.state['hotkey_registered'])

    def test_missing_connection_in_other_app_never_starts_menu_worker(self):
        service = self.service()
        with patch.object(bridge.background, 'owned_window', return_value=None), \
             patch.object(bridge.background, 'capture_setup_intent', return_value=None), \
             patch.object(bridge.threading, 'Thread') as thread:
            service.request('toggle')
        thread.assert_not_called()
        self.assertEqual(service.ack.call_args.args[1], 'cancelled')
        self.assertTrue(service.state['hotkey_registered'])

    def test_parking_failure_rebuild_requires_a_new_press_in_codex(self):
        service = self.service()
        service.state['control_details'] = {'kind': 'helper_parking', 'reason': 'overlaps_display'}
        helper = SimpleNamespace(hwnd=12, pid=42)
        intent = {'hwnd': 11, 'pid': 42}
        with patch.object(bridge.native, 'Windows') as windows, \
             patch.object(bridge.background, 'owned_window', return_value=helper), \
             patch.object(bridge.background, 'capture_setup_intent', side_effect=[None, intent]), \
             patch.object(bridge.threading, 'Thread') as thread:
            windows.return_value.has_primary_window.return_value = True
            service.request('toggle')
            thread.assert_not_called()
            service.request('toggle')
        self.assertTrue(intent['replace_helper'])
        thread.assert_called_once_with(target=service.worker, args=('toggle', None, intent), daemon=True)

    def test_background_does_not_retry_after_failure(self):
        service = self.service()
        with patch.object(bridge.threading, 'Thread') as thread, \
             patch.object(bridge.background, 'owned_window', return_value=None), \
             patch.object(bridge.control, 'status', return_value={}), \
             patch.object(bridge.native, 'Windows') as windows:
            windows.return_value.has_primary_window.return_value = True
            service.refresh_connection()
        thread.assert_not_called()

    def test_ready_releases_one_absolute_switch(self):
        service = self.service()
        service.pending_request = bridge.PendingSwitch('toggle', 'command', 'pet_original', 20)
        service.state.update(connection_state='ready', phase='idle')
        service.request = Mock()
        with patch.object(bridge.time, 'monotonic', return_value=5), \
             patch.object(bridge.native, 'preferences', return_value={'selected-avatar-id':'pet_original'}):
            service.dispatch_pending_switch()
            service.dispatch_pending_switch()
        service.request.assert_called_once_with('put-on', 'command')
        self.assertFalse(service.state['pending_switch'])

    def test_expiry_or_changed_selection_cancels_queued_switch(self):
        for now, selected_id in [(21,'pet_original'),(5,'pet_other')]:
            with self.subTest(now=now):
                service = self.service()
                service.state.update(connection_state='ready', phase='idle')
                service.pending_request = bridge.PendingSwitch('toggle', 'command', 'pet_original', 20)
                service.request = Mock()
                with patch.object(bridge.time, 'monotonic', return_value=now), \
                     patch.object(bridge.native, 'preferences', return_value={'selected-avatar-id':selected_id}):
                    service.dispatch_pending_switch()
                service.request.assert_not_called()
                self.assertIsNone(service.pending_request)
                self.assertEqual(service.ack.call_args.args[:2], ('command','cancelled'))

    def test_memory_saving_releases_only_when_idle_and_dormant_does_not_reconnect(self):
        service = self.service()
        service.state.update(connection_state='ready', phase='idle', memory_saving=True)
        with patch.object(bridge.time, 'monotonic', return_value=301), \
             patch.object(bridge.recovery_journal, 'JOURNAL') as journal, \
             patch.object(bridge.threading, 'Thread') as thread, \
             patch.object(bridge.background, 'close') as close, \
             patch.object(bridge.background, 'owned_window', return_value=SimpleNamespace(hwnd=11, pid=22)), \
             patch.object(bridge.background, 'release_helper_focus'), \
             patch.object(bridge.native, 'Windows') as windows:
            journal.exists.return_value = False
            service.busy = True
            self.assertFalse(service.maybe_release_idle_helper())
            service.busy = False
            self.assertTrue(service.maybe_release_idle_helper())
            thread.return_value.start.assert_called_once()
            service.release_idle_helper()
            close.assert_not_called()
            service.pool.close.assert_called_once()
            self.assertEqual(service.state['connection_state'], 'sleeping')
            service.refresh_connection()
            windows.return_value.has_primary_window.assert_called_once_with(22, exclude=11)
            thread.assert_called_once()

    def test_sleeping_mode_reuses_the_existing_connection_on_one_press(self):
        service = self.service()
        service.state.update(connection_state='sleeping', phase='sleeping', memory_saving=True)
        with patch.object(bridge.background, 'owned_window', return_value=SimpleNamespace(hwnd=11, pid=22)), \
             patch.object(bridge.background, 'capture_setup_intent') as capture, \
             patch.object(bridge.native, 'Windows') as windows, \
             patch.object(bridge.threading, 'Thread') as thread:
            windows.return_value.has_primary_window.return_value = True
            service.request('toggle')
        capture.assert_not_called()
        thread.assert_called_once_with(target=service.worker, args=('toggle', None, None), daemon=True)

    def test_only_the_last_main_window_loss_releases_a_marked_helper(self):
        service = self.service()
        service.connection_pid = 42
        service.state.update(phase='idle', connection_state='ready')
        helper = SimpleNamespace(hwnd=77, pid=42)
        with patch.object(bridge.native, 'Windows') as windows, \
             patch.object(bridge.background, 'owned_window', return_value=helper), \
             patch.object(bridge.background, 'release_helper_focus') as park, \
             patch.object(bridge.control, 'status', return_value={'running': True}), \
             patch.object(bridge.time, 'monotonic', side_effect=[7, 8, 9, 10]), \
             patch.object(bridge.threading, 'Thread') as thread:
            windows.return_value.has_primary_window.side_effect = [False, True, False, False]
            service.refresh_connection()
            thread.assert_not_called()
            service.refresh_connection()
            park.assert_called_once_with(helper)
            service.refresh_connection()
            thread.assert_not_called()
            service.refresh_connection()
        thread.assert_called_once_with(target=service.release_connection, args=(helper,), daemon=True)
        self.assertEqual(service.state['phase'], 'disconnecting')

    def test_disconnect_closes_only_switcher_resources_and_preserves_hotkey(self):
        service = self.service()
        service.busy = True
        helper = SimpleNamespace(hwnd=77, pid=42)
        with patch.object(bridge.native, 'Windows') as windows, \
             patch.object(bridge.background, 'close') as close, \
             patch.object(bridge.recovery_journal, 'recover') as recover, \
             patch.object(bridge, 'recover_native_visibility'), \
             patch.object(bridge, 'cg_visible', return_value=False), \
             patch.object(bridge, 'stop_cg') as stop:
            windows.return_value.has_primary_window.return_value = False
            service.release_connection(helper)
        service.pool.close.assert_called_once()
        stop.assert_called_once()
        recover.assert_called_once_with(False)
        close.assert_called_once_with(helper)
        self.assertFalse(service.busy)
        self.assertEqual(service.state['connection_state'], 'waiting_gpt')
        self.assertTrue(service.state['hotkey_registered'])

    def test_standalone_preview_is_ignored_by_bridge_cleanup(self):
        with patch.object(bridge.control, 'status', return_value={'running': True, 'preview': True}), \
             patch.object(bridge.cg_ipc, 'Ticket') as ticket:
            bridge.stop_cg()
            bridge.hide_cg()
            self.assertFalse(bridge.cg_visible())
        ticket.assert_not_called()
