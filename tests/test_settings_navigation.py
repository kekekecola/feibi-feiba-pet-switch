from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import background_uia as background


class SettingsNavigationTests(unittest.TestCase):
    def setUp(self):
        self.helper = SimpleNamespace(hwnd=21, pid=55)
        self.initial = Mock(name='initial Settings control')
        self.refreshed = Mock(name='fresh Settings control')
        self.pets = Mock(name='Pets sidebar entry')
        self.action = object()
        self.enterContext(patch.object(background, 'ensure_parked', return_value=self.helper))
        self.invoke = self.enterContext(patch.object(background, 'invoke_background'))
        self.refresh = self.enterContext(patch.object(background, 'refresh_setup_control', return_value=None))
        self.semantic = self.enterContext(patch.object(background, 'setup_action', return_value=self.action))
        self.execute = self.enterContext(patch.object(background.msaa_controls, 'execute'))
        self.click = self.enterContext(patch.object(background, 'click_setup_control'))

    def test_first_observed_pets_entry_finishes_navigation_without_a_second_action(self):
        destination = Mock(return_value=self.pets)
        self.assertIs(background.navigate_setup(self.initial, self.helper, 'settings', destination), self.pets)
        self.invoke.assert_called_once_with(self.initial)
        self.semantic.assert_not_called()
        self.click.assert_not_called()

    def test_closed_settings_menu_allows_delayed_pets_entry_without_another_action(self):
        destination = Mock(side_effect=lambda timeout: self.pets if self.refresh.called and timeout > 0 else None)
        self.assertIs(background.navigate_setup(self.initial, self.helper, 'settings', destination), self.pets)
        self.invoke.assert_called_once_with(self.initial)
        self.refresh.assert_called()
        self.assertGreaterEqual(destination.call_count, 2)
        self.semantic.assert_not_called()
        self.click.assert_not_called()

    def test_still_open_settings_menu_uses_the_fresh_control_for_semantic_recovery(self):
        self.refresh.return_value = self.refreshed
        destination = Mock(side_effect=lambda _timeout: self.pets if self.execute.called else None)
        self.assertIs(background.navigate_setup(self.initial, self.helper, 'settings', destination), self.pets)
        self.invoke.assert_called_once_with(self.initial)
        self.semantic.assert_called_once_with(self.refreshed, self.helper, 'settings')
        self.execute.assert_called_once_with(self.action)
        self.click.assert_not_called()

    def test_missing_settings_and_pets_entries_report_a_retryable_setup_failure(self):
        with self.assertRaises(background.SetupRouteUnavailable):
            background.navigate_setup(self.initial, self.helper, 'settings', Mock(return_value=None))
        self.invoke.assert_called_once_with(self.initial)
        self.semantic.assert_not_called()
        self.click.assert_not_called()

    def test_uncertain_pointer_delivery_is_not_converted_into_a_retryable_timeout(self):
        self.refresh.return_value = self.refreshed
        error = background.ParkingError('pointer_delivery_uncertain')
        self.click.side_effect = error
        with self.assertRaises(background.ParkingError) as failure:
            background.navigate_setup(self.initial, self.helper, 'settings', Mock(return_value=None))
        self.assertIs(failure.exception, error)
        self.invoke.assert_called_once_with(self.initial)
        self.execute.assert_called_once_with(self.action)
        self.click.assert_called_once_with(self.refreshed, self.helper, 'settings')
