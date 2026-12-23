"""Modern settings UI; exits before the capture/input loop starts."""
import argparse

from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Header, Input, Label, Select, Static, Switch, TabbedContent, TabPane

from .launcher import edit_value, fields, save_config, validate


GROUPS = [
    ('常用', 'general', ['capture_backend', 'output_backend', 'send_keys', 'no_preview',
                       'title', 'hwnd', 'mumu_instance', 'mumu_path', 'mumu_display',
                       'key_log', 'region', 'touch_delay_ms', 'delay_ms']),
    ('触摸输入', 'touch', ['adb_path', 'adb_serial', 'touch_server', 'touch_size',
                         'touch_flick_delay_ms', 'touch_flick_duration_ms', 'touch_flick_distance']),
    ('识别与性能', 'upper', ['top_band', 'observation_y', 'confirmation_y', 'lane_spacing',
                           'fps', 'process_width', 'cv_threads']),
    ('长押与滑条', 'holds', ['green_holds', 'green_slides', 'green_tail_release_ms',
                           'green_gap_ms', 'max_hold_ms']),
    ('Flick', 'flick', ['flicks', 'flick_tail_guard_ms',
                        'flick_delay_ms', 'flick_hold_ms', 'flick_tail_release_ms']),
    ('随机偏移', 'jitter', ['timing_jitter', 'jitter_mean_ms', 'jitter_sigma_ms', 'jitter_seed']),
    ('判定日志', 'judgments', ['judgment_monitor', 'judgment_roi', 'judgment_fps',
                             'judgment_threshold', 'judgment_templates']),
    ('底部识别', 'lower', ['bottom_delay_ms', 'bottom_flick_delay_ms',
                         'lower_band', 'lower_observation_y']),
]

LABELS = {
    'capture_backend': '截图方式',
    'mumu_path': 'MuMu 安装目录（可选）',
    'mumu_instance': 'MuMu 实例编号',
    'mumu_display': 'MuMu 显示器编号',
    'title': '窗口标题',
    'hwnd': '窗口句柄（可选）',
    'output_backend': '输入后端',
    'send_keys': '发送真实输入（键盘 / 触摸）',
    'key_log': '记录输入日志',
    'no_preview': '显示调试预览',
    'region': '识别模式',
    'touch_delay_ms': '触摸延迟 / ms（触摸模式生效）',
    'delay_ms': '[仅键盘] 顶部 / 全图延迟 / ms',
    'adb_path': 'ADB 路径',
    'adb_serial': '本地 ADB 地址',
    'touch_server': 'scrcpy 3.3.3 服务端路径',
    'touch_size': 'Android 横屏分辨率（宽 高）',
    'touch_flick_delay_ms': '触摸 Flick 延迟 / ms（可选）',
    'touch_flick_duration_ms': '触摸 Flick 滑动时长 / ms',
    'touch_flick_distance': '触摸 Flick 向上距离（900 高基准）',
    'top_band': '顶部识别范围 Y1 Y2（游戏 900 高基准）',
    'observation_y': '预识别线 Y（自动扣除 MuMu 顶栏）',
    'confirmation_y': '确认线 Y（0 为单线，留空自动 200）',
    'lane_spacing': '预识别线轨距（默认 43，MuMu 自动校准）',
    'fps': '采集帧率上限 / FPS',
    'process_width': '识别缩放宽度 / px',
    'cv_threads': 'OpenCV 线程数',
    'green_holds': '启用绿色长押',
    'green_slides': '启用滑条追踪（触摸连续滑 / 键盘换轨）',
    'green_tail_release_ms': '普通长押尾额外缓冲 / ms',
    'green_gap_ms': '绿带消失确认 / ms（兜底松手）',
    'max_hold_ms': '最长按住保护 / ms',
    'flicks': '启用 Flick 识别与输出',
    'flick_tail_guard_ms': '尾 Flick 保护期 / ms',
    'flick_delay_ms': '[仅键盘] 独立 Flick 延迟 / ms（可选）',
    'flick_hold_ms': '[仅键盘] Flick 宏键按住时长 / ms',
    'flick_tail_release_ms': '[仅键盘] 尾 Flick 后释放长押间隔 / ms',
    'timing_jitter': '启用随机偏移',
    'jitter_mean_ms': '均值 μ / ms',
    'jitter_sigma_ms': '标准差 σ / ms',
    'jitter_seed': '随机种子（可选）',
    'judgment_monitor': '监测画面判定字样',
    'judgment_roi': '判定区域 X Y 宽 高（1600×900）',
    'judgment_fps': '判定采样频率 / FPS',
    'judgment_threshold': '判定模板匹配阈值',
    'judgment_templates': '自定义判定模板目录（可选）',
    'bottom_delay_ms': '[仅键盘] 底部模式延迟 / ms',
    'bottom_flick_delay_ms': '[仅键盘] 底部模式 Flick 延迟 / ms（可选）',
    'lower_band': '底部识别范围 Y1 Y2',
    'lower_observation_y': '底部观察线 Y',
    # Advanced / legacy / preview-only settings
    'no_hotkeys': '启用全局快捷键',
    'crop': '手动裁剪区域 X Y 宽 高（可选）',
    'judgment_y': '底部判定线 Y（900 高基准）',
    'key_x': '七轨底部 X 坐标（1600 宽基准）',
    'hold_ms': '普通点击按住时长 / ms',
    'input_mode': '[仅键盘] 键盘输入方式（vk / scan）',
    'slide_overlap_ms': '[仅键盘] 滑条换轨重叠 / ms',
    'preview_width': '[仅预览] 预览窗口宽度 / px',
    'bottom_band': '[仅预览] 底部测速检测范围 Y1 Y2',
    'bottom_offset': '[仅预览] 底部测速线距判定线距离',
    'measure_tolerance_ms': '[仅预览] 底部测速匹配容差 / ms',
}

INVERT = {'no_preview', 'no_hotkeys'}
KEYBOARD_ONLY = {
    'delay_ms', 'input_mode', 'slide_overlap_ms',
    'flick_delay_ms', 'flick_hold_ms', 'flick_tail_release_ms',
    'bottom_delay_ms', 'bottom_flick_delay_ms',
}
TOUCH_ONLY = {
    'adb_path', 'adb_serial', 'touch_server', 'touch_size',
    'touch_delay_ms', 'touch_flick_delay_ms', 'touch_flick_duration_ms', 'touch_flick_distance',
}
PREVIEW_ONLY = {'preview_width', 'bottom_band', 'bottom_offset', 'measure_tolerance_ms'}
BOTTOM_ONLY = {'bottom_delay_ms', 'bottom_flick_delay_ms', 'lower_band', 'lower_observation_y'}
JITTER_ONLY = {'jitter_mean_ms', 'jitter_sigma_ms', 'jitter_seed'}
JUDGMENT_ONLY = {'judgment_roi', 'judgment_fps', 'judgment_threshold', 'judgment_templates'}


class ConfirmInput(ModalScreen[bool]):
    BINDINGS = [('escape', 'cancel', '返回')]
    CSS = '''
    ConfirmInput { align: center middle; background: $background 70%; }
    #confirm-box { width: 60; max-width: 95%; height: auto; border: thick $warning; padding: 1 2; }
    #confirm-box Horizontal { height: auto; align-horizontal: right; margin-top: 1; }
    #confirm-box Button { margin-left: 1; }
    '''

    def __init__(self, settings):
        super().__init__()
        self.settings = settings

    def compose(self) -> ComposeResult:
        with Vertical(id='confirm-box'):
            yield Label('确认发送真实输入', markup=False)
            values = self.settings
            if values['capture_backend'] == 'mumu' and values['output_backend'] == 'touch':
                stop = 'Ctrl+C 退出' if values['no_hotkeys'] else 'F10 暂停，F11 退出'
                yield Static(f"后台触摸会在切换窗口或最小化后继续。请确认 MuMu 实例 {values['mumu_instance']} "
                             f"对应 ADB {values['adb_serial']}，分辨率为 {values['touch_size']}。{stop}。", markup=False)
            else:
                yield Static('请确认目标窗口与输入后端。触摸模式需确认 ADB 实例和 Android 分辨率。', markup=False)
            with Horizontal():
                yield Button('返回设置', id='back')
                yield Button('确认启动', id='confirm', variant='warning')

    def on_mount(self):
        self.query_one('#back', Button).focus()

    def action_cancel(self):
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed):
        self.dismiss(event.button.id == 'confirm')


class SettingsApp(App[list[str] | None]):
    TITLE = 'Auto GBP · 启动设置'
    BINDINGS = [('ctrl+r', 'launch', '运行'), ('ctrl+s', 'save_launch', '保存并运行'),
                ('ctrl+q', 'cancel', '取消')]
    CSS = '''
    Screen { background: $background; }
    #path { height: auto; max-height: 3; padding: 0 2; color: $text-muted; }
    TabbedContent { height: 1fr; }
    TabPane { padding: 0 1; }
    .field { height: auto; min-height: 5; padding: 0 1; margin-bottom: 1; border-bottom: solid $panel; }
    .field.inactive { opacity: 0.45; }
    .field-row { height: 3; align-vertical: middle; }
    .field-row Label { width: 2fr; content-align: left middle; height: 3; }
    .field-row Input, .field-row Select { width: 3fr; }
    .field-row Switch { width: auto; }
    .hint { height: auto; color: $text-muted; }
    #status { height: auto; max-height: 4; padding: 0 2; color: $warning; }
    #actions { height: 3; align-horizontal: right; padding-right: 1; }
    #actions Button { min-width: 12; margin-left: 1; }
    '''

    def __init__(self, values, path):
        super().__init__()
        self.values = dict(values)
        self.path = path
        self.schema = fields()
        known = {key for _, _, keys in GROUPS for key in keys}
        self.groups = GROUPS + [('高级/旧项', 'advanced', [key for key in self.schema if key not in known])]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(f'配置：{self.path}  |  Tab 切换 · 空格切换开关 · 灰显项在当前模式下不生效', id='path', markup=False)
        with TabbedContent(id='tabs'):
            for title, group_id, keys in self.groups:
                with TabPane(title, id=group_id):
                    with VerticalScroll():
                        for key in keys:
                            action, value = self.schema[key], self.values[key]
                            with Vertical(classes='field', id='field-' + key):
                                with Horizontal(classes='field-row'):
                                    yield Label(LABELS.get(key, key.replace('_', '-')), markup=False)
                                    widget_id = 'setting-' + key
                                    if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction,
                                                           argparse.BooleanOptionalAction)):
                                        yield Switch(not value if key in INVERT else value, id=widget_id)
                                    elif action.choices:
                                        names = {'screen': '传统捕获（桌面区域）', 'mumu': 'MuMu SDK（后台截图）'} if key == 'capture_backend' else {}
                                        yield Select([(names.get(item, str(item)), item) for item in action.choices],
                                                     value=value, allow_blank=False, id=widget_id)
                                    else:
                                        text = '' if value is None else (' '.join(map(str, value)) if isinstance(value, (list, tuple)) else str(value))
                                        yield Input(value=text, placeholder='留空使用自动值' if action.default is None else '必填', id=widget_id)
                                hint = action.help or key
                                if key in INVERT:
                                    hint = '打开即启用此功能；保存时自动转换为 CLI 的 no-* 参数。'
                                yield Static(hint, classes='hint', markup=False)
        yield Static('修改只在运行后生效；“运行”不写配置。', id='status', markup=False)
        with Horizontal(id='actions'):
            yield Button('取消', id='cancel')
            yield Button('运行', id='run', variant='primary')
            yield Button('保存并运行', id='save-run', variant='success')
        yield Footer()

    def on_mount(self):
        self.sync_active_fields()

    def on_select_changed(self, event: Select.Changed):
        if event.select.id in ('setting-output_backend', 'setting-region', 'setting-capture_backend'):
            self.sync_active_fields()

    def on_switch_changed(self, event: Switch.Changed):
        if event.switch.id in ('setting-no_preview', 'setting-timing_jitter', 'setting-judgment_monitor', 'setting-send_keys'):
            self.sync_active_fields()

    def sync_active_fields(self):
        """Dim settings that do not take effect under the current backend/mode."""
        backend = self.query_one('#setting-output_backend', Select).value
        region = self.query_one('#setting-region', Select).value
        preview_on = self.query_one('#setting-no_preview', Switch).value
        jitter_on = self.query_one('#setting-timing_jitter', Switch).value
        judgment_on = self.query_one('#setting-judgment_monitor', Switch).value
        inactive = set()
        if self.query_one('#setting-capture_backend', Select).value == 'mumu':
            inactive.add('crop')
            if backend == 'touch' or not self.query_one('#setting-send_keys', Switch).value:
                inactive |= {'title', 'hwnd'}
        else:
            inactive |= {'mumu_path', 'mumu_instance', 'mumu_display'}
        inactive |= KEYBOARD_ONLY if backend == 'touch' else TOUCH_ONLY
        if not preview_on:
            inactive |= PREVIEW_ONLY
        if region != 'bottom':
            inactive |= BOTTOM_ONLY
        if not jitter_on:
            inactive |= JITTER_ONLY
        if not judgment_on:
            inactive |= JUDGMENT_ONLY
        for key in self.schema:
            self.query_one('#field-' + key, Vertical).set_class(key in inactive, 'inactive')

    def collect(self):
        result = dict(self.values)
        for key, action in self.schema.items():
            widget = self.query_one('#setting-' + key)
            try:
                if isinstance(widget, Switch):
                    result[key] = not widget.value if key in INVERT else widget.value
                elif isinstance(widget, Select):
                    result[key] = widget.value
                else:
                    text = widget.value
                    if not text.strip():
                        if action.default is not None:
                            raise ValueError('此项不能为空')
                        result[key] = None
                    else:
                        result[key] = edit_value(action, self.values[key], text)
            except ValueError as exc:
                for _, group_id, keys in self.groups:
                    if key in keys:
                        self.query_one('#tabs', TabbedContent).active = group_id
                widget.focus()
                raise ValueError(f'{LABELS.get(key, key)}：{exc}') from exc
        validate(result)
        return result

    def launch(self, save=False):
        try:
            values = self.collect()
        except ValueError as exc:
            self.query_one('#status', Static).update(f'无法启动：{exc}')
            return

        def finish(confirmed):
            if not confirmed:
                return
            try:
                if save:
                    save_config(self.path, values)
                self.exit(validate(values))
            except (OSError, ValueError) as exc:
                self.query_one('#status', Static).update(f'保存 / 启动失败：{exc}')

        if values['send_keys']:
            self.push_screen(ConfirmInput(values), finish)
        else:
            finish(True)

    def action_launch(self):
        self.launch()

    def action_save_launch(self):
        self.launch(save=True)

    def action_cancel(self):
        self.exit(None)

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == 'cancel':
            self.action_cancel()
        elif event.button.id in {'run', 'save-run'}:
            self.launch(save=event.button.id == 'save-run')
