import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import background_uia as background


class SetupInputTests(unittest.TestCase):
    def setUp(self):
        self.clock = 0
        self.windows = Mock()
        self.intent = {'hwnd': 17, 'input': 10}
        self.menu = Mock(ExpandCollapseState=0)
        for name, options in [
            ('time.monotonic', {'side_effect': lambda: self.clock}),
            ('time.sleep', {'side_effect': self.advance}),
            ('file_pattern', {'return_value': self.menu}),
        ]:
            target = background.time if name.startswith('time.') else background
            self.enterContext(patch.object(target, name.split('.')[-1], **options))

    def advance(self, seconds):
        self.clock += seconds

    def test_key_release_during_initial_wait_uses_original_press(self):
        with patch.object(background, 'same_foreground', return_value=True), \
             patch.object(background, 'input_tick', side_effect=lambda user: 10 if self.clock < .1 else 20):
            pattern, intent = background.wait_for_setup_menu(self.windows, Mock(), self.intent)
        self.assertIs(pattern, self.menu)
        self.assertEqual(intent['input'], 20)
        self.assertGreaterEqual(self.clock, .35)
        self.menu.Expand.assert_not_called()

    def test_leaving_window_cancels_even_if_input_then_settles(self):
        with patch.object(background, 'same_foreground', side_effect=lambda *_: self.clock < .08), \
             patch.object(background, 'input_tick', return_value=10):
            with self.assertRaisesRegex(RuntimeError, '前台窗口'):
                background.wait_for_setup_menu(self.windows, Mock(), self.intent)
        self.menu.Expand.assert_not_called()

    def test_temporary_loss_of_foreground_before_menu_search_keeps_the_request(self):
        self.intent['captured'] = self.clock
        self.menu.ExpandCollapseState = 1
        with patch.object(background, 'api', return_value=(self.windows, Mock())), \
             patch.object(background.native, 'automation') as automation, \
             patch.object(background, 'same_foreground', side_effect=lambda *_: self.clock >= .2), \
             patch.object(background, 'input_tick', return_value=10):
            with self.assertRaisesRegex(RuntimeError, '文件菜单正在使用'):
                background.provision(self.intent)
        self.assertGreaterEqual(self.clock, .2)
        automation.return_value.ControlFromHandle.assert_called_once_with(self.intent['hwnd'])
        self.menu.Expand.assert_not_called()

    def test_brief_focus_loss_during_menu_wait_can_recover_on_the_same_press(self):
        with patch.object(background, 'same_foreground', side_effect=lambda *_: not .08 <= self.clock < .24), \
             patch.object(background, 'input_tick', return_value=10):
            pattern, settled = background.wait_for_setup_menu(self.windows, Mock(), self.intent)
        self.assertIs(pattern, self.menu)
        self.assertEqual(settled['hwnd'], self.intent['hwnd'])
        self.menu.Expand.assert_not_called()

    def test_input_on_another_window_cancels_even_if_focus_returns(self):
        with patch.object(background, 'same_foreground', side_effect=lambda *_: not .08 <= self.clock < .24), \
             patch.object(background, 'input_tick', side_effect=lambda _: 10 if self.clock < .12 else 20):
            with self.assertRaisesRegex(RuntimeError, '前台窗口'):
                background.wait_for_setup_menu(self.windows, Mock(), self.intent)
        self.assertLess(self.clock, .24)
        self.menu.Expand.assert_not_called()

    def test_rebuild_keeps_the_unchanged_input_tick(self):
        self.intent['captured'] = -17
        with patch.object(background, 'same_foreground', return_value=True), \
             patch.object(background, 'input_tick', side_effect=lambda user: 10 if self.clock < .08 else 20):
            with self.assertRaisesRegex(RuntimeError, '后续输入'):
                background.wait_for_setup_menu(self.windows, Mock(), self.intent, require_same_input=True)
        self.menu.Expand.assert_not_called()

    def test_hotkey_held_down_does_not_lease_the_menu(self):
        self.windows.user32.GetAsyncKeyState.side_effect = lambda vk: 0x8000 if self.clock < .6 else 0
        with patch.object(background, 'same_foreground', return_value=True), \
             patch.object(background, 'input_tick', side_effect=lambda user: 10 if self.clock < .6 else 20):
            _, intent = background.wait_for_setup_menu(self.windows, Mock(), self.intent | {'trigger_vk': 119})
        self.assertEqual(intent['input'], 20)
        self.assertGreaterEqual(self.clock, .85)

    def test_continuous_input_times_out_without_opening_any_menu(self):
        with patch.object(background, 'same_foreground', return_value=True), \
             patch.object(background, 'input_tick', side_effect=lambda user: int(self.clock * 1000)):
            with self.assertRaisesRegex(RuntimeError, '输入持续变化'):
                background.wait_for_setup_menu(self.windows, Mock(), self.intent)
        self.menu.Expand.assert_not_called()
