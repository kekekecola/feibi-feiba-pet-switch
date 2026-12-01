import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import background_uia as background
import cg_ipc
import msaa_controls
import native_bridge
import player
from request_lifecycle import claim


class TransitionReadinessTests(unittest.TestCase):
    def helper_window(self, rect=(-1000, 0, -128, 600), dpi=96):
        return background.native.NativeWindow(11, 22, 'ChatGPT', 'Chrome_WidgetWin_1',
                                              True, 0, background.PARKED_STYLES, rect, dpi)

    def window_api(self):
        windows = Mock()
        windows.enumerate.return_value = []
        windows.user32.GetForegroundWindow.return_value = 99
        windows.user32.IsIconic.return_value = False
        windows.user32.IsZoomed.return_value = False
        windows.user32.MonitorFromRect.return_value = None
        return windows

    def test_prepare_without_helper_does_not_inspect_main_window(self):
        with patch.object(background, 'owned_window', return_value=None), patch.object(background, 'api') as api:
            with self.assertRaisesRegex(RuntimeError, '尚未连接'):
                background.prepare()
            api.assert_not_called()

    def test_one_shot_connection_never_touches_an_already_open_menu(self):
        windows = Mock()
        windows.enumerate.return_value = []
        pattern = Mock(ExpandCollapseState=1)
        intent = {'hwnd':11,'input':2,'captured':time.monotonic()}
        with patch.object(background, 'api', return_value=(windows,Mock())), \
             patch.object(background, 'same_foreground', return_value=True), \
             patch.object(background.ui_labels, 'pattern', return_value='new'), \
             patch.object(background.native, 'automation'), \
             patch.object(background, 'file_pattern', return_value=pattern):
            with self.assertRaisesRegex(RuntimeError,'文件菜单正在使用'):
                background.provision(intent)
        pattern.Expand.assert_not_called()
        pattern.Collapse.assert_not_called()

    def test_missing_window_entry_closes_only_the_menu_opened_for_f8(self):
        windows = Mock()
        windows.enumerate.return_value = []
        pattern = Mock(ExpandCollapseState=0)
        def expand(**kwargs):
            pattern.ExpandCollapseState = 1
        pattern.Expand.side_effect = expand
        intent = {'hwnd':11, 'pid':22, 'session':'22:1','input':2,'captured':time.monotonic()}
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(background, 'MENU_LEASE', Path(folder)/'lease.json'), \
             patch.object(background, 'api', return_value=(windows,Mock())), \
             patch.object(background, 'same_foreground', return_value=True), \
             patch.object(background, 'still_user_request', return_value=True), \
             patch.object(background, 'input_tick', return_value=2), \
             patch.object(background.ui_labels, 'pattern', return_value='new'), \
             patch.object(background.native, 'automation'), \
             patch.object(background, 'setup_control', return_value=None), \
             patch.object(background, 'file_pattern', return_value=pattern):
            with self.assertRaisesRegex(RuntimeError,'未找到新窗口入口'):
                background.provision(intent)
            self.assertFalse(background.MENU_LEASE.exists())
        pattern.Expand.assert_called_once()
        pattern.Collapse.assert_called_once()

    def test_first_press_waits_for_menu_and_respects_user_opening_it(self):
        windows = Mock()
        windows.enumerate.return_value = []
        opened = Mock(ExpandCollapseState=1)
        intent = dict(hwnd=11, input=2, captured=time.monotonic())
        with patch.object(background, 'api', return_value=(windows, Mock())), \
             patch.object(background, 'same_foreground', return_value=True), \
             patch.object(background, 'input_tick', return_value=2), \
             patch.object(background, 'still_user_request', return_value=True), \
             patch.object(background.native, 'automation'), \
             patch.object(background, 'file_pattern', side_effect=[None, opened]) as probe:
            with self.assertRaisesRegex(RuntimeError, '正在使用'):
                background.provision(intent)
        self.assertEqual(probe.call_count, 2)
        opened.Expand.assert_not_called()
        opened.Collapse.assert_not_called()

    def test_repark_requires_same_marked_window_before_selection(self):
        selector = background.BackgroundSelection.__new__(background.BackgroundSelection)
        selector.windows = self.window_api()
        selector.window = SimpleNamespace(hwnd=11, pid=22)
        user = selector.windows.user32
        user.GetForegroundWindow.return_value = 99
        user.GetSystemMetrics.return_value = 0
        moved = self.helper_window(rect=(0, 0, 800, 600))
        user.MonitorFromRect.return_value = 100
        with patch.object(background, 'api', return_value=(selector.windows, Mock())), \
             patch.object(background, 'window_from_state', side_effect=[moved, None]), \
             patch.object(background, 'invisible') as park, \
             patch.object(background.msaa_controls, 'execute') as execute:
            with self.assertRaisesRegex(RuntimeError, '未安全停放'):
                selector.select('feiba', object())
        park.assert_called_once_with(moved, to_right=False)
        execute.assert_not_called()
        user.EnableWindow.assert_not_called()

    def test_unrelated_or_withdrawn_cg_cannot_authorize_selection(self):
        ticket = cg_ipc.Ticket.__new__(cg_ipc.Ticket)
        ticket.command_id = 'a' * 32
        good = dict(running=True, visible=True, playback_command=ticket.command_id,
                    phase='holding', updated_at=time.time())
        for changes, expected in [({}, True), ({'playback_command':'b'*32}, False),
                                  ({'visible':False}, False), ({'phase':'idle'}, False),
                                  ({'updated_at':0}, False)]:
            with self.subTest(changes=changes), patch.object(cg_ipc.control, 'status', return_value=good | changes):
                self.assertEqual(ticket.is_visible(), expected)

    def test_cg_gate_runs_immediately_before_native_action(self):
        selector = background.BackgroundSelection.__new__(background.BackgroundSelection)
        selector.windows = self.window_api()
        selector.reused_cards = None
        user = selector.windows.user32
        user.GetForegroundWindow.return_value = 99
        user.GetSystemMetrics.return_value = 0
        selector.window = SimpleNamespace(hwnd=11, pid=22)
        helper = self.helper_window()
        with patch.object(background, 'api', return_value=(selector.windows, Mock())), \
             patch.object(background, 'window_from_state', return_value=helper), \
             patch.object(background.native, 'preferences', return_value={}), \
             patch.object(background.msaa_controls, 'execute') as execute:
            with self.assertRaisesRegex(RuntimeError, 'CG'):
                selector.select('feibi', object(), before_action=Mock(side_effect=RuntimeError('CG withdrawn')))
            execute.assert_not_called()
            self.assertEqual([call.args for call in user.EnableWindow.call_args_list], [(11, True), (11, False)])

    def test_reused_card_replaced_after_preparation_never_receives_a_native_action(self):
        selector = background.BackgroundSelection.__new__(background.BackgroundSelection)
        selector.windows = self.window_api()
        selector.window = self.helper_window()
        selector.reused_cards = {'feiba': object()}
        with patch.object(background, 'api', return_value=(selector.windows, Mock())), \
             patch.object(background, 'window_from_state', return_value=selector.window), \
             patch.object(background.native, 'preferences', return_value={}), \
             patch.object(msaa_controls, 'pet_actions_are_current', return_value=False), \
             patch.object(msaa_controls, 'execute') as execute:
            with self.assertRaisesRegex(RuntimeError, '卡片已变化'):
                selector.select('feiba', selector.reused_cards['feiba'])
        execute.assert_not_called()

    def test_conflict_or_disappearing_cg_aborts(self):
        ticket = Mock()
        conflict = threading.Event()
        ticket.is_visible.return_value = True
        with patch.object(native_bridge, 'cg_visible', return_value=True):
            native_bridge.confirm_playback(ticket, conflict)
            conflict.set()
            with self.assertRaises(RuntimeError):
                native_bridge.confirm_playback(ticket, conflict)
        conflict.clear()
        with patch.object(native_bridge, 'cg_visible', return_value=False):
            with self.assertRaises(RuntimeError):
                native_bridge.confirm_playback(ticket, conflict)

    def test_stale_page_cannot_repair_inside_animation(self):
        selector = background.BackgroundSelection.__new__(background.BackgroundSelection)
        selector.window = SimpleNamespace(hwnd=11)
        with patch.object(background.msaa_controls, 'pet_actions', side_effect=RuntimeError('stale')), \
             patch.object(background, 'prepare') as repair:
            with self.assertRaisesRegex(RuntimeError, '后台宠物页面失效'):
                selector.prepare('feibi', repair=False)
            repair.assert_not_called()

    def test_f8_recovers_loading_owned_helper_before_cg(self):
        helper = SimpleNamespace(hwnd=11, pid=22)
        selector = background.BackgroundSelection.__new__(background.BackgroundSelection)
        selector.window = helper
        missing = msaa_controls.PetControlsError(['菲比啾比', '菲八啾比'], [], {})
        card = object()
        with patch.object(background.msaa_controls, 'pet_actions', side_effect=missing), \
             patch.object(background, 'owned_window', return_value=helper), \
             patch.object(background, 'finish_prepare', return_value=card) as repair:
            self.assertIs(selector.prepare('feibi', reuse_only=True), card)
            repair.assert_called_once_with(helper, 'feibi')
            self.assertTrue(selector.repaired)

    def test_slow_list_arrival_waits_on_bound_window(self):
        helper = SimpleNamespace(hwnd=11)
        missing = msaa_controls.PetControlsError(['菲比啾比', '菲八啾比'], [], {})
        card = object()
        with patch.object(background.native,'automation'), patch.object(background,'find_setup_route',return_value=(None, None)), \
             patch.object(background.msaa_controls,'pet_actions',side_effect=[missing,missing,{'feibi':card}]) as read:
            self.assertIs(background._finish_prepare(helper,'feibi'),card)
        self.assertEqual([call.args[0] for call in read.call_args_list], [11,11,11])

    def test_slow_new_helper_waits_for_route_with_fewer_full_card_scans(self):
        helper, section = self.helper_window(), Mock()
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds

        def route(*args):
            return (None, None) if now < 12 else ('profile', section)

        missing = msaa_controls.PetControlsError(['菲比啾比', '菲八啾比'], [], {})
        with patch.object(background.native, 'automation') as automation, \
             patch.object(background.time, 'monotonic', side_effect=lambda: now), \
             patch.object(background.time, 'sleep', side_effect=advance), \
             patch.object(background, 'find_setup_route', side_effect=route) as routes, \
             patch.object(background, 'navigate_setup', return_value=section), \
             patch.object(background, 'ensure_parked'), \
             patch.object(background, 'setup_action'), \
             patch.object(background.msaa_controls, 'execute'), \
             patch.object(background.msaa_controls, 'pet_actions', side_effect=missing) as scan, \
             patch.object(background, 'wait_for_pet_actions', return_value={'feibi': object()}):
            self.assertTrue(background._finish_prepare(helper, fresh_helper=True)['prepared'])
        self.assertGreaterEqual(now, 12)
        self.assertLess(now, 12.2)
        self.assertGreaterEqual(routes.call_count, 50)
        self.assertLessEqual(scan.call_count, 6)
        self.assertEqual(automation.return_value.ControlFromHandle.call_count, 2)

    def test_prepared_cards_avoid_a_repeat_scan_and_fall_back_if_a_control_changed(self):
        selector = background.BackgroundSelection.__new__(background.BackgroundSelection)
        selector.window = self.helper_window()
        feibi, feiba = Mock(), Mock()
        for accessible, name in ((feibi, '菲比啾比'), (feiba, '菲八啾比')):
            accessible.accRole.return_value = 43
            accessible.accName.return_value = name
            accessible.accDefaultAction.return_value = 'Press'
        actions = {'feibi': (feibi, 0), 'feiba': (feiba, 0)}
        roles = {'feibi': {'name': '菲比啾比'}, 'feiba': {'name': '菲八啾比'}}
        fresh = object()
        with patch.object(background.native, 'preferences', return_value={'selected-avatar-id': 'pet_source'}), \
             patch.object(msaa_controls.pet_registry, 'load', return_value=roles), \
             patch.object(msaa_controls, 'pet_actions', return_value={'feiba': fresh}) as scan:
            prepared = background.prepared_result(selector.window, actions, None, True, reused=False)
            self.assertIs(selector.prepare('feiba', prepared_cards=prepared), actions['feiba'])
            scan.assert_not_called()
            feiba.accName.return_value = '已替换的控件'
            self.assertIs(selector.prepare('feiba', prepared_cards=prepared), fresh)
        scan.assert_called_once()

    def test_settings_destination_rebinds_to_the_current_route_of_the_same_window(self):
        windows, helper = self.window_api(), self.helper_window()
        old_root, new_root, pets = object(), object(), object()
        with patch.object(background, 'api', return_value=(windows, Mock())), \
             patch.object(background, 'window_from_state', return_value=helper) as live, \
             patch.object(background.native, 'automation') as auto, \
             patch.object(background, 'setup_control', side_effect=[None, pets]) as find, \
             patch.object(background.time, 'sleep'):
            auto.return_value.ControlFromHandle.side_effect = [old_root, new_root]
            self.assertIs(background.observe_setup_destination(helper, 'pets', 1), pets)
        self.assertEqual(live.call_count, 2)
        self.assertEqual([call.args for call in find.call_args_list], [(old_root, 'pets', 0), (new_root, 'pets', 0)])

    def test_fresh_helper_uses_ready_navigation_before_searching_for_pet_cards(self):
        helper, settings_entry, pets_entry = SimpleNamespace(hwnd=11), Mock(), Mock()
        with patch.object(background.native, 'automation'), \
             patch.object(background, 'find_setup_route', return_value=('settings', settings_entry)), \
             patch.object(background, 'navigate_setup', return_value=pets_entry) as navigate, \
             patch.object(background, 'ensure_parked'), \
             patch.object(background, 'setup_action'), \
             patch.object(background.msaa_controls, 'execute'), \
             patch.object(background.msaa_controls, 'pet_actions') as scan, \
             patch.object(background, 'wait_for_pet_actions', return_value={'feibi': object()}) as wait:
            self.assertTrue(background._finish_prepare(helper, fresh_helper=True)['prepared'])
        self.assertIs(navigate.call_args.args[0], settings_entry)
        scan.assert_not_called()
        wait.assert_called_once_with(11, 4)

    def test_pet_navigation_retries_semantically_before_sending_pointer_messages(self):
        helper, section = self.helper_window(), Mock()
        missing = msaa_controls.PetControlsError(['菲比啾比'], [], {})
        card = object()
        with patch.object(background.native, 'automation'), \
             patch.object(background, 'find_setup_route', return_value=('pets', section)), \
             patch.object(background, 'setup_control', return_value=section), \
             patch.object(background, 'ensure_parked'), \
             patch.object(background, 'setup_action'), \
             patch.object(background.msaa_controls, 'execute'), \
             patch.object(background.msaa_controls, 'pet_actions', side_effect=missing), \
             patch.object(background, 'wait_for_pet_actions', side_effect=[missing, {'feiba': card}]), \
             patch.object(background, 'invoke_background') as invoke, \
             patch.object(background, 'click_background') as click:
            self.assertIs(background._finish_prepare(helper, target='feiba', fresh_helper=True), card)
        invoke.assert_called_once_with(section)
        click.assert_not_called()

    def test_parking_uses_fresh_dimensions_after_dpi_change(self):
        windows = self.window_api()
        first = self.helper_window(rect=(0, 0, 800, 600), dpi=96)
        resized = self.helper_window(rect=(-900, 0, 350, 900), dpi=144)
        parked = self.helper_window(rect=(-1400, 0, -150, 900), dpi=144)
        windows.user32.MonitorFromRect.side_effect = [100, 100, None]
        with patch.object(background, 'api', return_value=(windows, Mock())), \
             patch.object(background, 'window_from_state', side_effect=[first, resized, parked]), \
             patch.object(background, 'invisible') as move, \
             patch.object(background.time, 'sleep'):
            self.assertIs(background.ensure_parked(first, alpha=1), parked)
        self.assertEqual([call.args[0] for call in move.call_args_list], [first, resized])
        windows.user32.SetLayeredWindowAttributes.assert_called_once_with(11, 0, 1, 2)

    def test_helper_taking_focus_aborts_without_moving_or_clicking_it(self):
        windows = self.window_api()
        helper = self.helper_window()
        windows.user32.GetForegroundWindow.return_value = helper.hwnd
        with patch.object(background, 'api', return_value=(windows, Mock())), \
             patch.object(background, 'window_from_state', return_value=helper), \
             patch.object(background, 'invisible') as move, \
             patch.object(background.time, 'monotonic', side_effect=[0, 1]):
            with self.assertRaises(background.ParkingError) as failure:
                background.click_background(Mock(), helper)
        self.assertEqual(failure.exception.details['reason'], 'helper_has_focus')
        move.assert_not_called()
        windows.user32.SendMessageTimeoutW.assert_not_called()

    def test_pointer_messages_abort_if_helper_moves_after_control_lookup(self):
        windows = self.window_api()
        helper = self.helper_window()
        moved = self.helper_window(rect=(-1050, 0, -178, 600))
        control = Mock(BoundingRectangle=SimpleNamespace(left=-768, right=-700, top=50, bottom=100))
        with patch.object(background, 'api', return_value=(windows, Mock())), \
             patch.object(background, 'ensure_parked', return_value=helper), \
             patch.object(background, 'window_from_state', return_value=moved):
            with self.assertRaises(background.ParkingError) as failure:
                background.click_background(control, helper)
        self.assertEqual(failure.exception.details['reason'], 'geometry_changed')
        windows.user32.SendMessageTimeoutW.assert_not_called()

    def test_profile_uses_parked_window_after_short_unsuccessful_expand(self):
        control, helper, settings = Mock(), Mock(), Mock()
        control.GetPattern.return_value.ExpandCollapseState = 0
        with patch.object(background.native, 'automation'), \
             patch.object(background, 'ensure_parked'), \
             patch.object(background, 'click_background') as click, \
             patch.object(background, 'setup_action') as semantic:
            destination = Mock(side_effect=[None, settings])
            self.assertIs(background.navigate_setup(control, helper, 'profile', destination), settings)
        click.assert_called_once_with(control, helper)
        semantic.assert_not_called()
        self.assertEqual([call.args[0] for call in destination.call_args_list], [.75, 1])

    def test_expanded_profile_is_never_clicked_again(self):
        control = Mock()
        control.GetPattern.return_value.ExpandCollapseState = 1
        with patch.object(background.native, 'automation'), \
             patch.object(background, 'ensure_parked'), \
             patch.object(background, 'click_background') as click:
            with self.assertRaisesRegex(RuntimeError, '个人资料菜单已打开'):
                background.navigate_setup(control, Mock(), 'profile', lambda timeout: None)
        click.assert_not_called()

    def test_profile_can_use_fallback_after_parked_click_was_rejected(self):
        control, helper, settings = Mock(), Mock(), Mock()
        control.GetPattern.return_value.ExpandCollapseState = 0
        destination = Mock(side_effect=[None, None, settings])
        with patch.object(background.native, 'automation'), \
             patch.object(background, 'ensure_parked'), \
             patch.object(background, 'click_background', side_effect=[RuntimeError('window moved'), None]) as click, \
             patch.object(background, 'setup_action'), \
             patch.object(background.msaa_controls, 'execute'):
            self.assertIs(background.navigate_setup(control, helper, 'profile', destination), settings)
        self.assertEqual(click.call_count, 2)

    def test_setup_snapshot_prioritizes_settings_and_refuses_ambiguous_entries(self):
        from uiautomation.uiautomation import _AutomationClient

        root, auto = Mock(), Mock()
        auto.ControlType = SimpleNamespace(MenuItemControl=50011, ButtonControl=50000,
                                           HyperlinkControl=50005, TabItemControl=50019)
        nodes = [SimpleNamespace(CachedControlType=50000, CachedName='profile'),
                 SimpleNamespace(CachedControlType=50011, CachedName='settings')]
        snapshot = Mock(Length=len(nodes))
        snapshot.GetElement.side_effect = nodes.__getitem__
        root.Element.FindAllBuildCache.return_value = snapshot
        auto.Control.CreateControlFromElement.side_effect = lambda node: node
        with patch.object(background.native, 'automation', return_value=auto), \
             patch.object(background.ui_labels, 'pattern', side_effect=lambda key: '^' + key + '$'), \
             patch.object(_AutomationClient, 'instance'):
            args = (root, ('pets', 'settings', 'profile'))
            self.assertEqual(background.find_setup_route(*args), ('settings', nodes[1]))
            root.Element.FindAllBuildCache.assert_called_once()
            nodes.append(SimpleNamespace(CachedControlType=50000, CachedName='settings'))
            snapshot.Length = len(nodes)
            with self.assertRaisesRegex(RuntimeError, '不唯一'):
                background.find_setup_route(*args)

    def test_setup_uses_matched_child_and_recovers_if_provider_replaces_it(self):
        from comtypes import COMError

        control, accessible = Mock(), Mock()
        legacy = control.GetPattern.return_value
        legacy.Role, legacy.Name, legacy.DefaultAction, legacy.ChildId = 43, '设置', 'click', 3
        legacy.GetIAccessible.return_value = accessible
        helper = SimpleNamespace(hwnd=11)
        with patch.object(background.native, 'automation'), \
             patch.object(background.ui_labels, 'pattern', return_value='^设置$'), \
             patch.object(background.msaa_controls, 'semantic_action') as fallback:
            self.assertEqual(background.setup_action(control, helper, 'settings'), (accessible, 3))
            fallback.assert_not_called()
            legacy.GetIAccessible.side_effect = COMError(-2147220991, 'stale element', None)
            self.assertIs(background.setup_action(control, helper, 'settings'), fallback.return_value)
            self.assertEqual(fallback.call_args.args[0], helper.hwnd)

    def test_ambiguous_list_is_not_repaired_or_clicked(self):
        selector = background.BackgroundSelection.__new__(background.BackgroundSelection)
        selector.window = SimpleNamespace(hwnd=11)
        error = msaa_controls.PetControlsError([], ['菲比啾比'], {'菲比啾比':2})
        with patch.object(background.msaa_controls, 'pet_actions', side_effect=error), \
             patch.object(background, 'finish_prepare') as repair:
            with self.assertRaises(msaa_controls.PetControlsError):
                selector.prepare('feibi', reuse_only=True)
            repair.assert_not_called()

    def test_stale_pet_controls_do_not_start_cg(self):
        selector = Mock()
        selector.prepare.side_effect = RuntimeError('stale controls')
        with patch.object(native_bridge.native, 'selected_form', return_value='feibi'), \
             patch.object(native_bridge.native, 'Windows'), \
             patch.object(native_bridge.native, 'find_overlay', return_value=(Mock(), [0, 0, 192, 208])), \
             patch.object(native_bridge.native, 'preferences', return_value={}), \
             patch.object(native_bridge.background, 'BackgroundSelection', return_value=selector), \
             patch.object(native_bridge, 'ensure_cg'), patch.object(native_bridge, 'trace_focus'), \
             patch.object(native_bridge.cg_ipc, 'Ticket') as ticket:
            with self.assertRaisesRegex(RuntimeError, 'stale controls'):
                native_bridge.transition('take-off', Mock())
            ticket.assert_not_called()

    def waiting_player(self):
        obj = player.Player.__new__(player.Player)
        obj.state = player.FormState('feibi')
        obj.phase = 'idle'
        obj.preview = False
        obj.transition = [object(), object()]
        obj.root = Mock()
        obj.renderer = Mock()
        obj._draw = Mock()
        obj._ack = Mock()
        obj._write_status = Mock()
        obj._refresh_size_once = Mock()
        obj._advance_transition = Mock()
        with patch.object(player,'native_pet_size',return_value=112), patch.object(player,'window_dpi',return_value=96):
            obj.request('play-take-off', 'a'*32, {'await_native':True})
        return obj

    def test_cg_waits_for_confirmation_of_same_playback(self):
        obj = self.waiting_player()
        self.assertEqual(obj.phase, 'awaiting_native')
        obj._draw.assert_called_once_with(obj.transition[0])
        obj._advance_transition.assert_not_called()
        obj.request('confirm-native', 'b'*32, {'playback_id':'c'*32})
        obj._advance_transition.assert_not_called()
        obj.request('confirm-native', 'b'*32, {'playback_id':'a'*32})
        obj._advance_transition.assert_called_once()
        self.assertEqual(obj.phase, 'transition')

    def test_unconfirmed_cg_cancels_without_transforming(self):
        obj = self.waiting_player()
        obj.cancel_transition()
        obj.request('confirm-native', 'b'*32, {'playback_id':'a'*32})
        obj._advance_transition.assert_not_called()
        obj.renderer.hide.assert_called_once()
        self.assertEqual(obj.state.form, 'feibi')
        self.assertEqual(obj._ack.call_args_list[0].args[:2], ('a'*32, 'cancelled'))

    def test_reported_old_overlay_is_not_counted_as_completed(self):
        native = native_bridge.native
        windows = Mock()
        windows.user32.GetWindowThreadProcessId.side_effect = lambda hwnd, pid: setattr(pid._obj, 'value', 22)
        windows.user32.IsWindowVisible.return_value = True
        with patch.object(native, 'automation'), patch.object(native, 'exists', side_effect=[True, False]), \
             patch.object(native.time, 'monotonic', side_effect=[0, 3]):
            with self.assertRaisesRegex(RuntimeError, '旧形态'):
                native.confirm_visible_overlay(windows, SimpleNamespace(hwnd=11, pid=22), 'feibi', 'feiba')

    def test_switch_accepts_confirmed_replacement_native_window(self):
        native = native_bridge.native
        windows = Mock()
        windows.user32.IsWindowVisible.return_value = False
        with patch.object(native, '_find_overlay_once', return_value=(SimpleNamespace(hwnd=99), (0, 0, 192, 208))), \
             patch.object(native, 'automation') as auto, patch.object(native, 'exists', side_effect=[False, True]):
            form = native.confirm_visible_overlay(windows, SimpleNamespace(hwnd=11, pid=22), 'feibi', 'feiba')
            self.assertEqual(form, 'feiba')
            auto.return_value.ControlFromHandle.assert_called_once_with(99)

    def test_delayed_cg_command_expires_before_it_can_start(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(cg_ipc, 'RUNTIME', Path(folder)):
            ticket = cg_ipc.Ticket('play-put-on')
            data = json.loads((Path(folder) / 'commands' / (ticket.command_id+'.json')).read_text())
            self.assertEqual(data['expires_at'] - data['issued_at'], 3)
            with patch('request_lifecycle.time.time', return_value=data['expires_at']+1):
                self.assertFalse(claim(Path(folder) / 'decisions', data))

    def test_helper_is_hidden_and_disabled_even_when_preparation_fails(self):
        windows, helper = self.window_api(), self.helper_window()
        with patch.object(background, 'api', return_value=(windows, Mock())), \
             patch.object(background, 'window_from_state', return_value=helper), \
             patch.object(background, '_finish_prepare', side_effect=RuntimeError('menu failed')):
            with self.assertRaisesRegex(RuntimeError, 'menu failed'):
                background.finish_prepare(helper)
            self.assertEqual([call.args[2] for call in windows.user32.SetLayeredWindowAttributes.call_args_list], [1, 0])
            self.assertEqual(windows.user32.EnableWindow.call_args.args, (11, False))

    def test_reused_helper_returns_focus_only_if_input_still_belongs_to_the_same_press(self):
        for input_tick, should_restore in [(10, True), (11, False)]:
            with self.subTest(input_tick=input_tick):
                windows, helper = self.window_api(), self.helper_window()
                user = windows.user32
                user.GetWindowThreadProcessId.side_effect = lambda _, pid: setattr(pid._obj, 'value', helper.pid)
                windows.process_session.return_value = '22:1'
                original = {'hwnd': 99, 'pid': helper.pid, 'session': '22:1', 'input': 10}

                def finish(*args, **kwargs):
                    user.GetForegroundWindow.return_value = helper.hwnd
                    return {'prepared': True}

                with patch.object(background, 'api', return_value=(windows, Mock())), \
                     patch.object(background, 'capture_setup_intent', return_value=original), \
                     patch.object(background, 'input_tick', return_value=input_tick), \
                     patch.object(background, 'window_from_state', return_value=helper), \
                     patch.object(background, '_finish_prepare', side_effect=finish), \
                     patch.object(background, 'invisible'), \
                     patch.object(background.threading, 'Thread'):
                    self.assertTrue(background.finish_prepare(helper)['prepared'])
                self.assertEqual(user.SetForegroundWindow.call_count, int(should_restore))
                if should_restore:
                    user.SetForegroundWindow.assert_called_once_with(original['hwnd'])

    def test_helper_is_outside_all_monitors_and_never_topmost(self):
        windows=Mock();user=windows.user32
        user.GetSystemMetrics.side_effect=lambda index:{76:-1920,77:-300}[index]
        setter=Mock();helper=self.helper_window(rect=(0,0,1400,900))
        helper.exstyle = 0x40000
        with patch.object(background,'api',return_value=(windows,setter)), \
             patch.object(background, 'window_from_state', return_value=helper):
            background.invisible(helper,alpha=1)
        style=setter.call_args.args[2]
        self.assertTrue(style&0x20);self.assertTrue(style&0x08000000)
        self.assertFalse(style&0x40000)
        args=user.SetWindowPos.call_args.args
        self.assertEqual(args[1].value,1) # HWND_BOTTOM, never HWND_TOPMOST
        self.assertLess(args[2]+1400,-1920)
        self.assertTrue(args[6] & 0x0010)

    def test_parking_happens_before_helper_can_receive_input(self):
        windows, helper = self.window_api(), self.helper_window()
        events = []
        windows.user32.EnableWindow.side_effect=lambda hwnd,enabled:events.append(('enabled',enabled))
        with patch.object(background,'api',return_value=(windows,Mock())), \
             patch.object(background,'window_from_state',return_value=helper), \
             patch.object(background, 'ensure_parked', return_value=helper) as park, \
             patch.object(background,'_finish_prepare',return_value={'prepared':True}):
            park.side_effect = lambda window, alpha: events.append(('park', alpha)) or helper
            background.finish_prepare(helper)
        self.assertEqual(events[0],('park',1))
        self.assertEqual(events[1],('enabled',True))
        self.assertEqual(events[-1],('enabled',False))
