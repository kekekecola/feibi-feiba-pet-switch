import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch,Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
import paths
import native_bridge
import control_room


class LocalUiWakeTests(unittest.TestCase):
    def test_direct_managed_script_uses_shared_runtime(self):
        with tempfile.TemporaryDirectory() as folder,patch.dict(os.environ,{},clear=True):
            home=Path(folder)
            app=home/'versions'/'review'/'app';app.mkdir(parents=True)
            (home/'current.json').write_text('{}');(home/'launcher.py').touch()
            self.assertEqual(paths.runtime_directory(app).resolve(),(home/'runtime').resolve())

    def test_user_closed_window_is_not_reopened_by_watchdog(self):
        bridge=native_bridge.Bridge.__new__(native_bridge.Bridge)
        bridge.closing=False;bridge.room_open_nonce='nonce';bridge.update=Mock();bridge.close_room=Mock()
        with patch.object(native_bridge.control,'read_json',return_value=dict(nonce='nonce',closed_by_user=True,visible=False,updated_at=time.time()-30)):
            bridge.verify_room('nonce',None,False,0)
        bridge.update.assert_called_once_with(control_room_error=None)
        bridge.close_room.assert_not_called()

    def test_unacknowledged_alive_process_is_restarted_once(self):
        bridge=native_bridge.Bridge.__new__(native_bridge.Bridge)
        bridge.closing=False;bridge.room_open_nonce='nonce';bridge.update=Mock();bridge.close_room=Mock();bridge.open_room=Mock()
        with patch.object(native_bridge.control,'read_json',return_value={}):
            bridge.verify_room('nonce',None,False,0)
            bridge.close_room.assert_called_once()
            bridge.open_room.assert_called_once_with(None,True)
            bridge.close_room.reset_mock();bridge.verify_room('nonce',None,True,0)
            bridge.close_room.assert_not_called()
            self.assertTrue(bridge.update.call_args.kwargs['control_room_error'])

    def test_cold_start_polls_past_stale_heartbeat_until_current_ack(self):
        bridge = native_bridge.Bridge.__new__(native_bridge.Bridge)
        bridge.root, bridge.update, bridge.close_room = Mock(), Mock(), Mock()
        bridge.closing, bridge.room_open_nonce = False, 'new'
        states = [dict(nonce='old', closed_by_user=True),
                  dict(nonce='new', visible=True, updated_at=time.time())]
        with patch.object(native_bridge.control, 'read_json', side_effect=states):
            bridge.verify_room('new', None, False, time.monotonic() + 8)
            bridge.root.after.call_args.args[1]()
        bridge.close_room.assert_not_called()
        bridge.update.assert_called_once_with(control_room_error=None)

    def test_retry_reuses_request_instead_of_publishing_another_nonce(self):
        bridge = native_bridge.Bridge.__new__(native_bridge.Bridge)
        bridge.room_processes, bridge.root = [], Mock()
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(native_bridge, 'RUNTIME', Path(folder)), \
             patch.object(native_bridge.ctypes, 'WinDLL'), \
             patch.object(native_bridge.subprocess, 'Popen') as spawn:
            bridge.open_room('diagnostics')
            nonce = bridge.room_open_nonce
            self.assertIn('--bridge-request', spawn.call_args.args[0])
            bridge.room_processes.clear()
            with patch.object(native_bridge, 'write_json') as publish:
                bridge.open_room('diagnostics', retry=True)
            publish.assert_not_called()
            self.assertEqual(bridge.room_open_nonce, nonce)

    def test_superseded_request_does_not_restart_the_newer_room(self):
        bridge = native_bridge.Bridge.__new__(native_bridge.Bridge)
        bridge.closing, bridge.room_open_nonce = False, 'tray'
        bridge.close_room, bridge.open_room = Mock(), Mock()
        with patch.object(native_bridge.control, 'read_json', side_effect=[{}, {'nonce':'external'}]):
            bridge.verify_room('tray', 'diagnostics', False, 0)
        bridge.close_room.assert_not_called()
        bridge.open_room.assert_not_called()

    def test_already_running_room_receives_original_bridge_nonce(self):
        kernel = Mock()
        with tempfile.TemporaryDirectory() as folder, patch.object(control_room, 'DATA', Path(folder)), \
             patch.object(control_room.ctypes, 'WinDLL', return_value=kernel), \
             patch.object(control_room.ctypes, 'get_last_error', return_value=183), \
             patch.object(control_room, 'ControlRoom') as room:
            request = {'nonce':'bridge-id', 'page':'diagnostics'}
            control_room.write_room_json('control-room-request.json', request)
            control_room.run(bridge_request=True)
            self.assertEqual(control_room.read('control-room-request.json'), request)
            control_room.run('hotkeys')
            latest = control_room.read('control-room-request.json')
            self.assertNotEqual(latest['nonce'], request['nonce'])
            self.assertEqual(latest['page'], 'hotkeys')
        room.assert_not_called()

    def test_heartbeat_retries_brief_sharing_denial_and_cleans_temp(self):
        replace = os.replace
        attempts = []
        def replace_after_unlock(source, target):
            attempts.append(source)
            if len(attempts) == 1:
                raise PermissionError('shared by reader')
            replace(source, target)
        with tempfile.TemporaryDirectory() as folder, patch.object(control_room, 'DATA', Path(folder)), \
             patch.object(control_room.time, 'sleep'):
            name = 'control-room-heartbeat.json'
            with patch.object(control_room.os, 'replace', side_effect=replace_after_unlock):
                control_room.write_room_json(name, {'nonce':'ack'})
            self.assertEqual(len(attempts), 2)
            with patch.object(control_room.os, 'replace', side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    control_room.write_room_json(name, {'nonce':'later'})
            self.assertEqual(control_room.read(name), {'nonce':'ack'})
            self.assertEqual(list(Path(folder).glob('*.tmp')), [])
