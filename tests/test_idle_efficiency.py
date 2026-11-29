from pathlib import Path
import sys,tempfile,json,time
from unittest.mock import Mock,patch
import unittest
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
import background_uia as b
import native_bridge as bridge
import native_uia as native


class IdleEfficiencyTests(unittest.TestCase):
    def test_known_helper_does_not_enumerate_system_windows(self):
        with tempfile.TemporaryDirectory() as folder:
            state=Path(folder)/'state.json';state.write_text(json.dumps({'hwnd':11,'pid':22}))
            windows=Mock();expected=object()
            with patch.object(b,'STATE',state),patch.object(b,'api',return_value=(windows,Mock())), \
                 patch.object(b,'window_from_state',return_value=expected):
                self.assertIs(b.owned_window(),expected)
                windows.enumerate.assert_not_called()

    def test_reused_hwnd_or_missing_marker_is_rejected(self):
        windows=Mock();windows.user32.GetWindowThreadProcessId.side_effect=lambda h,p:setattr(p._obj,'value',22)
        windows.user32.GetPropW.return_value=0
        self.assertIsNone(b.window_from_state(windows,{'hwnd':11,'pid':22}))
        windows.user32.GetPropW.return_value=b.MARKER_VALUE
        self.assertIsNone(b.window_from_state(windows,{'hwnd':11,'pid':33}))

    def test_ready_connection_never_runs_periodic_full_preparation(self):
        obj=bridge.Bridge.__new__(bridge.Bridge)
        obj.closing=False;obj.busy=False;obj.next_health_check=0
        obj.connection_pid=22
        obj.state={'phase':'idle', 'connection_state':'ready'};obj.update=Mock()
        helper = SimpleNamespace(hwnd=11, pid=22)
        with patch.object(bridge.background,'owned_window',return_value=helper) as owned, \
             patch.object(bridge.background,'release_helper_focus') as park, \
             patch.object(bridge.native,'Windows') as windows, \
             patch.object(bridge.threading,'Thread') as thread:
            windows.return_value.has_primary_window.return_value = True
            obj.refresh_connection()
            obj.update.assert_not_called()
            owned.assert_called_once_with(recover=False)
            park.assert_called_once_with(helper)
            thread.assert_not_called()
        self.assertGreater(obj.next_health_check,time.monotonic())

    def test_read_only_lookup_does_not_scan_or_park_orphan_windows(self):
        windows = Mock()
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(b, 'STATE', Path(folder) / 'absent.json'), \
             patch.object(b, 'api', return_value=(windows, Mock())), \
             patch.object(b, 'invisible') as park:
            self.assertIsNone(b.owned_window(recover=False))
        windows.enumerate.assert_not_called()
        park.assert_not_called()

    def test_primary_window_detection_ignores_helpers_and_accepts_minimized_main(self):
        windows = native.Windows.__new__(native.Windows)
        main = native.NativeWindow(10, 22, 'ChatGPT', 'Chrome_WidgetWin_1', True, 0,
                                   0, (-32000, -32000, -31900, -31900), 96)
        overlay = native.NativeWindow(11, 22, 'ChatGPT', 'Chrome_WidgetWin_1', True, 0, 0x8, (0, 0, 100, 100), 96)
        helper = native.NativeWindow(12, 22, 'ChatGPT', 'Chrome_WidgetWin_1', True, 0, 0, (0, 0, 100, 100), 96)
        with patch.object(windows, 'enumerate', return_value=[main, overlay, helper]) as enum:
            self.assertTrue(windows.has_primary_window(22, exclude=12))
            enum.assert_called_once_with(22)
        with patch.object(windows, 'enumerate', return_value=[overlay, helper]):
            self.assertFalse(windows.has_primary_window(22, exclude=12))

    def test_known_pet_heartbeat_skips_global_client_state(self):
        with patch.object(native,'preferences',return_value={'selected-avatar-id':'pet_known'}), \
             patch.object(native.pet_registry,'load',return_value={'feibi':{'id':'pet_known','name':'Feibi'}}), \
             patch.object(native.pet_registry,'refresh') as refresh,patch.dict(native.PET_IDS),patch.dict(native.PET_NAMES):
            self.assertEqual(native.selected_form(refresh=False),'feibi')
            refresh.assert_not_called()

    def test_unknown_pet_id_still_refreshes_import_mapping(self):
        with patch.object(native,'preferences',return_value={'selected-avatar-id':'pet_new'}), \
             patch.object(native.pet_registry,'load',return_value={'feibi':{'id':'pet_old','name':'Feibi'}}), \
             patch.object(native.pet_registry,'refresh',return_value={'feibi':{'id':'pet_new','name':'Feibi'}}) as refresh, \
             patch.dict(native.PET_IDS,{},clear=True),patch.dict(native.PET_NAMES,{},clear=True):
            self.assertEqual(native.selected_form(refresh=False),'feibi')
            refresh.assert_called_once_with('pet_new')
