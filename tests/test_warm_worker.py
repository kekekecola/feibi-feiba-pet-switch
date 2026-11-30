from contextlib import nullcontext
from pathlib import Path
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from isolated_calls import ClientClosed, WarmWorker
import cg_ipc
import native_bridge as bridge
from request_lifecycle import claim

SERVER = '''import sys,json,os,time
print(json.dumps({'ready':True}),flush=True)
for line in sys.stdin:
 r=json.loads(line)
 if r['action']=='slow':time.sleep(30)
 print(json.dumps({'job':r['job'],'result':{'pid':os.getpid()}}),flush=True)
'''


class WarmWorkerTests(unittest.TestCase):
    def test_running_player_is_reused_without_another_launch(self):
        with patch.object(bridge.control, 'status', return_value={'running': True, 'preview': False}), \
             patch.object(bridge, 'start_cg') as start:
            bridge.ensure_cg()
        start.assert_not_called()

    def test_worker_does_not_launch_cg_when_helper_preparation_fails(self):
        request = {'job': 'test-job', 'action': 'toggle', 'token': 'a' * 32, 'intent': {'hwnd': 17}}
        automation = Mock()
        automation.UIAutomationInitializerInThread.return_value = nullcontext()
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(bridge, 'RUNTIME', Path(folder)), \
             patch.object(bridge.sys, 'argv', ['native_bridge.py', '--worker-server']), \
             patch.object(bridge.sys, 'stdin', io.StringIO(json.dumps(request) + '\n')), \
             patch.object(bridge.sys, 'stdout', output), \
             patch.object(bridge.sys, 'coinit_flags', create=True), \
             patch.object(output, 'reconfigure', create=True), \
             patch.object(bridge.native, 'dpi_awareness'), \
             patch.object(bridge.native, 'automation', return_value=automation), \
             patch.object(bridge.maintenance, 'configure_logging'), \
             patch.object(bridge.background, 'prepare', side_effect=TimeoutError('setup timed out')), \
             patch.object(bridge, 'ensure_cg') as ensure_cg, \
             patch.object(bridge, 'start_cg') as start_cg, \
             self.assertLogs(level='ERROR'):
            self.assertEqual(bridge.main(), 1)
        ensure_cg.assert_not_called()
        start_cg.assert_not_called()
        messages = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(messages, [
            {'ready': True},
            {'job': 'test-job', 'error': 'setup timed out', 'control_details': None},
        ])

    def test_bridge_hides_cg_before_restoring_native_on_worker_failure(self):
        service = bridge.Bridge.__new__(bridge.Bridge)
        service.lock = threading.RLock()
        service.busy = True
        service.update, service.ack, service.pool = Mock(), Mock(), Mock()
        service.pool.run.side_effect = TimeoutError('setup timed out')
        actions = Mock()
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(bridge, 'RUNTIME', Path(folder)), \
             patch.object(bridge, 'start_cg') as start_cg, \
             patch.object(bridge, 'hide_cg', side_effect=actions.hide), \
             patch.object(bridge, 'cg_visible', return_value=False), \
             patch.object(bridge.background, 'release_helper_focus'), \
             patch.object(bridge.control, 'status', return_value={'running': False}), \
             patch.object(bridge.recovery_journal, 'recover', side_effect=actions.restore), \
             patch.object(bridge.native, 'selected_form', return_value='feibi'), \
             self.assertLogs(level='ERROR'):
            service.worker('toggle', None, {'hwnd': 17})
        start_cg.assert_not_called()
        self.assertEqual(actions.mock_calls, [call.hide(), call.restore(False)])
        self.assertEqual(service.ack.call_args.args[1], 'failed')

    def test_two_calls_reuse_one_process(self):
        worker=WarmWorker([sys.executable,'-u','-c',SERVER])
        try:
            first=worker.run('toggle','a'*32,3)
            second=worker.run('toggle','b'*32,3)
            self.assertEqual(first['pid'],second['pid'])
        finally:worker.close()

    def test_timeout_ends_worker_and_next_call_restarts(self):
        worker=WarmWorker([sys.executable,'-u','-c',SERVER])
        try:
            first=worker.run('toggle','a'*32,3)
            with self.assertRaises(TimeoutError):worker.run('slow','b'*32,.15)
            self.assertIsNone(worker.process)
            self.assertNotEqual(worker.run('toggle','c'*32,3)['pid'],first['pid'])
        finally:worker.close()

    def test_host_closure_cancels_inflight_work_and_reaps_the_process(self):
        worker = WarmWorker([sys.executable, '-u', '-c', SERVER])
        try:
            worker.start()
            process = worker.process
            started = time.monotonic()
            with self.assertRaises(ClientClosed):
                worker.run('slow', 'c' * 32, 20, cancelled=lambda: time.monotonic() - started > .25)
            self.assertLess(time.monotonic() - started, 3)
            self.assertIsNone(worker.process)
            self.assertIsNotNone(process.poll())
        finally:
            worker.close()

    def test_direct_ipc_receipt_and_failure(self):
        with tempfile.TemporaryDirectory() as folder,patch.object(cg_ipc,'RUNTIME',Path(folder)):
            for outcome,code in [('completed',0),('cancelled',1)]:
                ticket=cg_ipc.Ticket('play-take-off',hold=True)
                command=json.loads(next((Path(folder)/'commands').glob(ticket.command_id+'.json')).read_text())
                self.assertTrue(command['hold'])
                ticket.path.parent.mkdir(exist_ok=True)
                ticket.path.write_text(json.dumps({'command_id':ticket.command_id,'result':outcome}))
                output,_=ticket.communicate(1)
                self.assertEqual(ticket.returncode,code)
                self.assertEqual(json.loads(output)['result'],outcome)

    def test_cancelled_queued_cg_cannot_start_later(self):
        with tempfile.TemporaryDirectory() as folder,patch.object(cg_ipc,'RUNTIME',Path(folder)):
            ticket=cg_ipc.Ticket('play-take-off',hold=True)
            command=json.loads((Path(folder)/'commands'/(ticket.command_id+'.json')).read_text())
            ticket.terminate()
            self.assertFalse(claim(Path(folder)/'cg-decisions',command))
