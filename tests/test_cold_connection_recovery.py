from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import background_uia as background


class ColdConnectionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.first = SimpleNamespace(hwnd=11, pid=42)
        self.replacement = SimpleNamespace(hwnd=12, pid=42)
        self.intent = {'hwnd': 5, 'pid': 42, 'input': 100, 'captured': 1}
        self.settled = dict(self.intent, input=101)
        self.windows = Mock()
        self.actions = object()
        patchers = {
            'owned_window': dict(return_value=None),
            'provision': dict(side_effect=[(self.first, self.settled), (self.replacement, self.settled)]),
            'finish_prepare': dict(side_effect=[background.SetupRouteUnavailable(), self.actions]),
            'cleanup_connection_menu': {},
            'selected_pet_id': dict(return_value='pet_source'),
            'api': dict(return_value=(self.windows, Mock())),
            'settle_helper_retry': dict(return_value=self.settled),
            'still_user_request': dict(return_value=True),
            'window_from_state': dict(side_effect=[self.first, None]),
            'close': {},
        }
        for name, options in patchers.items():
            setattr(self, name, self.enterContext(patch.object(background, name, **options)))
        self.enterContext(patch.object(background.time, 'monotonic', return_value=17))

    def test_blank_first_helper_closes_before_replacement_in_same_request(self):
        order = Mock()
        order.attach_mock(self.provision, 'provision')
        order.attach_mock(self.finish_prepare, 'finish')
        order.attach_mock(self.close, 'close')
        order.attach_mock(self.cleanup_connection_menu, 'cleanup')
        on_retry = Mock()
        self.assertIs(background.prepare(self.intent, capture_cards=True, on_helper_retry=on_retry), self.actions)
        self.assertEqual(order.mock_calls, [
            call.provision(self.intent, on_foreground_wait=None),
            call.finish(self.first, allow_created_foreground=True, capture_cards=True, focus_intent=self.settled,
                        left_main=ANY),
            call.cleanup(),
            call.close(self.first),
            call.provision(self.settled, retry=True),
            call.finish(self.replacement, allow_created_foreground=True, capture_cards=True, focus_intent=self.settled,
                        left_main=None),
            call.cleanup(),
        ])
        on_retry.assert_called_once_with()

    def test_no_quiet_foreground_lease_prevents_rebuilding(self):
        self.settle_helper_retry.return_value = None
        with self.assertRaises(background.SetupRouteUnavailable):
            background.prepare(self.intent)
        self.provision.assert_called_once_with(self.intent, on_foreground_wait=None)
        self.close.assert_not_called()

    def test_previous_helper_must_be_gone_before_reopening_the_menu(self):
        self.window_from_state.side_effect = [self.first, self.first]
        with self.assertRaises(background.SetupRouteUnavailable):
            background.prepare(self.intent)
        self.close.assert_called_once_with(self.first)
        self.provision.assert_called_once_with(self.intent, on_foreground_wait=None)

    def test_failed_replacement_cannot_create_a_third_helper(self):
        self.finish_prepare.side_effect = [background.SetupRouteUnavailable(), background.SetupRouteUnavailable()]
        with self.assertRaises(background.SetupRouteUnavailable):
            background.prepare(self.intent)
        self.assertEqual(self.provision.call_count, 2)
        self.assertEqual(self.cleanup_connection_menu.call_count, 2)

    def test_changed_pet_prevents_rebuilding(self):
        self.selected_pet_id.side_effect = ['pet_source', 'pet_other']
        with self.assertRaises(background.SetupRouteUnavailable):
            background.prepare(self.intent)
        self.close.assert_not_called()

    def test_navigation_failure_does_not_restart_helper(self):
        self.finish_prepare.side_effect = RuntimeError('后台导航没有响应：profile')
        with self.assertRaisesRegex(RuntimeError, '后台导航没有响应'):
            background.prepare(self.intent)
        self.close.assert_not_called()
        self.provision.assert_called_once_with(self.intent, on_foreground_wait=None)

    def test_settings_without_pet_entry_can_rebuild_with_the_original_press(self):
        self.finish_prepare.side_effect = [background.SetupRouteUnavailable('pets'), self.actions]
        self.assertIs(background.prepare(self.intent), self.actions)
        self.close.assert_called_once_with(self.first)
        self.provision.assert_called_with(self.settled, retry=True)

    def test_unusable_coordinates_before_any_pointer_delivery_can_rebuild(self):
        self.finish_prepare.side_effect = [background.ParkingError('control_outside_helper'), self.actions]
        self.assertIs(background.prepare(self.intent), self.actions)
        self.close.assert_called_once_with(self.first)
        self.provision.assert_called_with(self.settled, retry=True)

    def test_pointer_delivery_timeout_does_not_rebuild_or_repeat_the_action(self):
        self.finish_prepare.side_effect = background.ParkingError('pointer_delivery_uncertain')
        with self.assertRaises(background.ParkingError):
            background.prepare(self.intent)
        self.close.assert_not_called()
        self.provision.assert_called_once_with(self.intent, on_foreground_wait=None)
