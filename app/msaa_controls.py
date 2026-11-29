"""Call native MSAA actions directly, without UIA's activation wrapper."""
import ctypes
from ctypes import wintypes
import pet_registry

# Standard MSAA selection controls. Text/image descendants are deliberately
# excluded even when Chromium advertises a click action on them.
ACTION_ROLES = {34, 43, 44, 45}


class PetControlsError(RuntimeError):
    def __init__(self, missing, duplicates, counts, limit=False):
        self.details = dict(missing=missing, duplicates=duplicates, matches=counts, traversal_limited=limit)
        parts = []
        if missing:
            parts.append('后台未读到宠物卡片：' + '、'.join(missing) + '；请确认两只在客户端宠物库可见且名称与配置一致')
        if duplicates:
            parts.append('存在同名可操作条目：' + '、'.join(duplicates) + '；请选定保留的一套或改成唯一名称')
        if limit:
            parts.append('控件树超过读取限制，不能确认唯一目标')
        super().__init__('；'.join(parts) + '。尚未执行原生选择。')


class ActionCollector:
    def __init__(self, names, roles):
        self.names, self.roles = names, roles
        self.matches = {form:[] for form in names}
        self.observed = {}
        self.seen = set()

    def add(self, identity, name, role, default_action, action):
        if identity in self.seen:
            return
        self.seen.add(identity)
        if role not in ACTION_ROLES or not default_action:
            return
        for form in self.names:
            if pet_registry.matches(form, name, self.roles):
                self.matches[form].append(action)
                self.observed[form] = name

    def resolve(self, limited=False):
        counts = {self.names[form]:len(items) for form,items in self.matches.items()}
        missing = [self.names[form] for form,items in self.matches.items() if not items]
        duplicates = [self.names[form]+'（'+str(len(items))+'项）' for form,items in self.matches.items() if len(items)>1]
        if missing or duplicates or limited:
            raise PetControlsError(missing, duplicates, counts, limited)
        pet_registry.observe_names(self.observed)
        return {form:items[0] for form,items in self.matches.items()}


def scan_actions(hwnd, inspect_action, include=lambda name: True):
    import comtypes
    from comtypes.automation import VARIANT
    from comtypes.gen.UIAutomationClient import IAccessible
    oleacc = ctypes.WinDLL('oleacc')
    oleacc.AccessibleObjectFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD,
        ctypes.POINTER(comtypes.GUID), ctypes.POINTER(ctypes.POINTER(IAccessible))]
    oleacc.AccessibleChildren.argtypes = [ctypes.POINTER(IAccessible), ctypes.c_long,
        ctypes.c_long, ctypes.POINTER(VARIANT), ctypes.POINTER(ctypes.c_long)]
    root = ctypes.POINTER(IAccessible)()
    result = oleacc.AccessibleObjectFromWindow(hwnd, 0xfffffffc,
        ctypes.byref(IAccessible._iid_), ctypes.byref(root))
    if result != 0 or not root:
        raise RuntimeError('无法读取后台原生 MSAA 控件。')
    walked = set()
    limited = False
    visited = 0
    anchors = {}

    def identity(obj):
        unknown = obj.QueryInterface(comtypes.IUnknown)
        key = ctypes.cast(unknown, ctypes.c_void_p).value
        anchors.setdefault(key, unknown)  # Keep identities alive for this scan.
        return key

    def inspect(obj, child):
        try:
            role = obj.accRole(child)
            if role not in ACTION_ROLES:
                return
            name = str(obj.accName(child) or '')
            if not include(name):
                return
            default_action = obj.accDefaultAction(child)
        except comtypes.COMError:
            # A node missing a property must not hide all of its siblings or
            # descendants, especially when Chromium is reloading the page.
            return
        inspect_action((identity(obj),child), name, role, default_action, (obj,child))

    def walk(obj, depth=0):
        nonlocal visited, limited
        key = identity(obj)
        if key in walked:
            return
        walked.add(key)
        visited += 1
        if depth > 40 or visited > 8000:
            limited = True
            return
        try:
            inspect(obj, 0)
            count = int(obj.accChildCount)
            if count <= 0:
                return
            for offset in range(0, min(count,8000),128):
                size = min(128,count-offset)
                children = (VARIANT * size)()
                retrieved = ctypes.c_long()
                oleacc.AccessibleChildren(obj, offset, size, children, ctypes.byref(retrieved))
                for child in children[:retrieved.value]:
                    if child.vt in (9, 13):
                        try:
                            element = child.value.QueryInterface(IAccessible)
                        except comtypes.COMError:
                            limited = True
                            continue
                        walk(element, depth + 1)
                    elif child.vt == 3:
                        inspect(obj, child.value)
                if visited > 8000:
                    break
            if count>8000:
                limited=True
        except comtypes.COMError:
            return

    walk(root)
    return limited


def pet_actions(hwnd, names):
    roles = pet_registry.load()
    collector = ActionCollector(names, roles)
    limited = scan_actions(hwnd, collector.add,
        lambda name: any(pet_registry.matches(form, name, roles) for form in names))
    return collector.resolve(limited)


def pet_actions_are_current(actions, names):
    """Check the retained controls from one complete scan before reusing it."""
    from comtypes import COMError

    if actions.keys() != names.keys():
        return False
    roles = pet_registry.load()
    try:
        for form, (accessible, child) in actions.items():
            if accessible.accRole(child) not in ACTION_ROLES or not accessible.accDefaultAction(child):
                return False
            name = accessible.accName(child) or ''
            matches = {candidate for candidate in names if pet_registry.matches(candidate, name, roles)}
            if matches != {form}:
                return False
    except (COMError, KeyError):
        return False
    return True


def semantic_action(hwnd, pattern):
    """Setup navigation across Chromium menu-item/button role differences."""
    import re
    matches = {}
    def collect(identity, name, role, default_action, action):
        if default_action and re.search(pattern, name):
            matches[identity] = action
    limited = scan_actions(hwnd, collect, lambda name: re.search(pattern, name) is not None)
    if limited or len(matches) != 1:
        raise RuntimeError('后台导航入口缺失或不唯一，未执行操作。')
    return next(iter(matches.values()))


def execute(action):
    accessible, child_id = action
    accessible.accDoDefaultAction(child_id)
