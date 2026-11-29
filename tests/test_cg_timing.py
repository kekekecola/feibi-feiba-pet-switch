from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import player


class CGTimingTests(unittest.TestCase):
    def start_waiting(self, action):
        cg = player.Player.__new__(player.Player)
        cg.closed = False
        cg.state = player.FormState('feibi')
        cg.phase = 'idle'
        cg.preview = False
        cg.transition = [object(), object(), object()]
        cg.transition_delay = 160
        cg.root = Mock()
        cg.renderer = Mock()
        cg.renderer.visible.return_value = True
        cg._ack = Mock()
        cg._draw = Mock()
        cg._refresh_size_once = Mock()
        cg._save_state = Mock()
        cg._write_status = Mock()
        with patch.object(player, 'native_pet_size', return_value=112), \
             patch.object(player, 'window_dpi', return_value=96):
            cg.request(action, 'play', {'await_native': True, 'hold': True})
        return cg

    def test_early_confirmation_waits_only_until_first_frame_duration(self):
        with patch.object(player.time, 'monotonic', return_value=0.0) as now:
            cg = self.start_waiting('play-take-off')
            cg._draw.assert_called_once_with(cg.transition[0])
            now.return_value = 0.100
            cg.request('confirm-native', 'confirm', {'playback_id': 'play'})
            cg.root.after.assert_called_with(60, cg._advance_transition)
            cg._draw.assert_called_once_with(cg.transition[0])
            now.return_value = 0.160
            cg.root.after.call_args.args[1]()
        self.assertEqual(cg._draw.call_args_list, [call(cg.transition[0]), call(cg.transition[1])])
        cg.root.after.assert_called_with(160, cg._advance_transition)

    def test_late_confirmation_advances_once_and_keeps_remaining_frames(self):
        with patch.object(player.time, 'monotonic', return_value=0.0) as now:
            cg = self.start_waiting('play-put-on')
            now.return_value = 0.250
            cg.request('confirm-native', 'confirm', {'playback_id': 'play'})
            self.assertEqual(cg._draw.call_args_list, [call(cg.transition[2]), call(cg.transition[1])])
            cg.root.after.assert_called_with(160, cg._advance_transition)
            cg.root.after.call_args.args[1]()
            self.assertEqual(cg._draw.call_args_list[-1], call(cg.transition[0]))
            cg.root.after.assert_called_with(160, cg._advance_transition)
            cg.root.after.call_args.args[1]()
        self.assertEqual(cg.state.form, 'feibi')
        self.assertEqual(cg.phase, 'holding')
        cg._ack.assert_called_with('play', 'completed', player.FORM_NAMES['feibi'])
