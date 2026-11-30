import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import background_uia as background


class SetupCoordinatesTests(unittest.TestCase):
    def setUp(self):
        self.helper = background.native.NativeWindow(
            11, 22, 'ChatGPT', 'Chrome_WidgetWin_1', True, 0,
            background.PARKED_STYLES, (-1000, 0, -128, 600), 144,
        )
        self.windows = Mock()
        self.user = self.windows.user32
        self.user.GetForegroundWindow.return_value = 99
        self.user.IsIconic.return_value = False
        self.user.IsZoomed.return_value = False
        self.user.MonitorFromRect.return_value = None
        self.user.ScreenToClient.return_value = True
        self.user.SendMessageTimeoutW.return_value = True
        self.stale = Mock(BoundingRectangle=SimpleNamespace(left=100, right=160, top=50, bottom=100))
        self.fresh = Mock(BoundingRectangle=SimpleNamespace(left=-768, right=-700, top=50, bottom=100))

    def test_outside_coordinates_are_refreshed_on_the_same_helper_before_any_messages(self):
        with patch.object(background, 'api', return_value=(self.windows, Mock())), \
             patch.object(background, 'ensure_parked', return_value=self.helper) as park, \
             patch.object(background, 'window_from_state', return_value=self.helper), \
             patch.object(background.native, 'automation') as auto, \
             patch.object(background, 'setup_control', return_value=self.fresh) as lookup:
            background.click_setup_control(self.stale, self.helper, 'pets')
        auto.return_value.ControlFromHandle.assert_called_once_with(11)
        lookup.assert_called_once_with(auto.return_value.ControlFromHandle.return_value, 'pets', .5)
        self.assertEqual(park.call_count, 3)
        self.assertEqual(
            [call.args[:2] for call in self.user.SendMessageTimeoutW.call_args_list],
            [(11, 0x0200), (11, 0x0201), (11, 0x0202)],
        )

    def test_a_second_stale_control_is_rejected_without_further_click_attempts(self):
        with patch.object(background, 'api', return_value=(self.windows, Mock())), \
             patch.object(background, 'ensure_parked', return_value=self.helper), \
             patch.object(background, 'refresh_setup_control', return_value=self.stale) as lookup:
            with self.assertRaises(background.ParkingError) as result:
                background.click_setup_control(self.stale, self.helper, 'pets')
        self.assertEqual(result.exception.details['reason'], 'control_outside_helper')
        lookup.assert_called_once_with(self.helper, 'pets')
        self.user.SendMessageTimeoutW.assert_not_called()

    def test_loss_of_ownership_rejects_messages_and_relookup(self):
        with patch.object(background, 'api', return_value=(self.windows, Mock())), \
             patch.object(background, 'ensure_parked', return_value=self.helper), \
             patch.object(background, 'window_from_state', return_value=None), \
             patch.object(background, 'refresh_setup_control') as lookup:
            with self.assertRaises(background.ParkingError) as result:
                background.click_setup_control(self.fresh, self.helper, 'pets')
        self.assertEqual(result.exception.details['reason'], 'ownership_changed')
        lookup.assert_not_called()
        self.user.SendMessageTimeoutW.assert_not_called()

    def test_renderer_that_stops_belonging_to_the_helper_is_not_clicked(self):
        self.user.EnumChildWindows.side_effect = lambda hwnd, callback, data: callback(12, data)
        self.user.GetClassNameW.side_effect = lambda hwnd, name, size: setattr(name, 'value', 'Chrome_RenderWidgetHostHWND')

        def renderer_rect(hwnd, rect):
            rect._obj.left, rect._obj.top, rect._obj.right, rect._obj.bottom = self.helper.rect
            return True

        self.user.GetWindowRect.side_effect = renderer_rect
        self.user.IsChild.return_value = False
        with patch.object(background, 'api', return_value=(self.windows, Mock())), \
             patch.object(background, 'ensure_parked', return_value=self.helper), \
             patch.object(background, 'window_from_state', return_value=self.helper):
            with self.assertRaises(background.ParkingError) as result:
                background.click_background(self.fresh, self.helper)
        self.assertEqual(result.exception.details['reason'], 'renderer_changed')
        self.user.IsChild.assert_called_once_with(11, 12)
        self.user.SendMessageTimeoutW.assert_not_called()

    def test_pointer_timeout_cleans_up_without_retrying_or_opening_a_different_control(self):
        self.user.SendMessageTimeoutW.side_effect = [True, False]
        with patch.object(background, 'api', return_value=(self.windows, Mock())), \
             patch.object(background, 'ensure_parked', return_value=self.helper), \
             patch.object(background, 'window_from_state', return_value=self.helper), \
             patch.object(background, 'refresh_setup_control') as lookup:
            with self.assertRaises(background.ParkingError) as result:
                background.click_setup_control(self.fresh, self.helper, 'profile')
        self.assertEqual(result.exception.details['reason'], 'pointer_delivery_uncertain')
        lookup.assert_not_called()
        self.assertEqual(
            [call.args[:2] for call in self.user.PostMessageW.call_args_list],
            [(11, 0x0202), (11, 0x001f)],
        )

    def test_remaining_stale_profile_geometry_can_use_a_fresh_semantic_control(self):
        self.stale.GetPattern.return_value = None
        destination = Mock(side_effect=[None, self.fresh])
        action = object()
        with patch.object(background, 'ensure_parked', return_value=self.helper), \
             patch.object(background.native, 'automation'), \
             patch.object(background, 'click_setup_control',
                          side_effect=background.ParkingError('control_outside_helper')) as click, \
             patch.object(background, 'refresh_setup_control', return_value=self.fresh), \
             patch.object(background, 'setup_action', return_value=action) as semantic, \
             patch.object(background.msaa_controls, 'execute') as execute:
            result = background.navigate_setup(self.stale, self.helper, 'profile', destination)
        self.assertIs(result, self.fresh)
        click.assert_called_once()
        semantic.assert_called_once_with(self.fresh, self.helper, 'profile')
        execute.assert_called_once_with(action)

    def test_profile_with_uncertain_pointer_delivery_cannot_invoke_a_semantic_fallback(self):
        self.stale.GetPattern.return_value = None
        with patch.object(background, 'ensure_parked', return_value=self.helper), \
             patch.object(background.native, 'automation'), \
             patch.object(background, 'click_setup_control',
                          side_effect=background.ParkingError('pointer_delivery_uncertain')), \
             patch.object(background, 'setup_action') as semantic, \
             patch.object(background, 'invoke_background') as invoke:
            with self.assertRaises(background.ParkingError):
                background.navigate_setup(self.stale, self.helper, 'profile', Mock(return_value=None))
        semantic.assert_not_called()
        invoke.assert_not_called()
