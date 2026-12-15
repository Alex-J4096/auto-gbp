"""Persistent multi-touch transport and non-blocking gesture scheduling."""
from contextlib import contextmanager
from pathlib import Path
import heapq
import time

from .tap_output import TapScheduler, FlickTailMixin, CrossingTracker

from adb_gbp_touch import Adb, Touch, connection


class LaneTouchOutput:
    def __init__(self, sock, size, key_x, judgment_y, focus):
        self.touch = Touch(sock, *size, log=False)
        self.focus = focus
        self.tokens = {}
        self.points = [(min(size[0] - 1, round(x * size[0] / 1600)),
                        min(size[1] - 1, round(judgment_y * size[1] / 900))) for x in key_x]

    def focused(self, hwnd):
        return self.focus(hwnd)

    def send(self, key, up=False):
        if key not in 'asdfjkl':
            raise ValueError('send 仅用于兼容轨道按键；触摸手势必须使用 TouchScheduler')
        pointer = 'asdfjkl'.index(key)
        self.touch.event(1 if up else 0, pointer, *self.points[pointer])

    def release_all(self):
        self.touch.release_all()
        self.tokens.clear()

    def point(self, lane):
        lane = max(0., min(6., lane))
        left = min(5, int(lane))
        fraction = lane - left
        return (round(self.points[left][0] * (1 - fraction) + self.points[left + 1][0] * fraction),
                self.points[left][1])

    def down(self, token, lane):
        if token in self.tokens:
            raise ValueError('重复触点身份')
        pointer = next((i for i in range(10) if i not in self.touch.active), None)
        if pointer is None:
            raise RuntimeError('触点超过 10 个，停止输出')
        self.tokens[token] = pointer
        self.touch.event(0, pointer, *self.point(lane))

    def move(self, token, point):
        self.touch.event(2, self.tokens[token], *point)

    def up(self, token):
        pointer = self.tokens[token]
        self.touch.event(1, pointer, *self.touch.active[pointer])
        del self.tokens[token]


class TouchSlideController(FlickTailMixin):
    """Follow uniquely matched ribbons with a stable identity, never key handoff."""
    def __init__(self, spacing=43, gap_ms=60, tail_release_ms=0, flick_guard_ms=250):
        self.tracker = CrossingTracker(spacing)
        self.gap, self.tail_release, self.flick_guard = gap_ms / 1000, tail_release_ms / 1000, flick_guard_ms / 1000
        self.active, self.sequence = {}, 0

    def detach_spare_key(self, lane):
        return None

    def update(self, nodes, ribbon, width, height, line_y, now, positions=None):
        transitions, _, _ = self.update_frame(nodes, ribbon, width, height, line_y, now, positions)
        return transitions

    def update_frame(self, nodes, ribbon, width, height, line_y, now, positions=None,
                     *, flick_tracker=None, flick_events=()):
        """Resolve ordinary boundaries before assigning flick tails or new ribbons."""
        positions = list(positions or [])
        transitions = []
        crossings = self.tracker.update(nodes, width, height, line_y, now, ribbon=ribbon)
        if self.tracker.confirmation_y:
            # A straight hold has no remaining lateral movement to schedule.
            # Confirm early only if the same contact is still centred at the
            # far line. Turns, merges and neighbours wait for the face itself.
            stationary = set()
            for state in self.active.values():
                lane = state['lane']
                nearby = [p for p in positions if abs(p - lane) <= .9]
                if (state.get('last_move') is not None and state['gap_start'] is None
                        and abs(state['position'] - lane) <= .1 and len(nearby) == 1
                        and abs(nearby[0] - lane) <= .1
                        and sum(abs(s['position'] - lane) <= .9 for s in self.active.values()) == 1):
                    stationary.add(lane)
            crossings.extend(self.tracker.stationary_tails(now, stationary))
        movement_time = now - self.tracker.transit
        tracks = {t['id']: t for t in self.tracker.tracks}
        roles = {i: t.get('green_role') if t.get('role_frames', 0) >= 2 else 'unknown'
                 for i, t in tracks.items()}
        # Match all terminal faces against the previous identities together.
        # A new ribbon must not pull a finger away before its tail is resolved.
        terminal_matches = {
            note_id: [identity for identity, state in self.active.items()
                      if abs(state['position'] - lane) <= .9]
            for note_id, lane, _ in crossings if roles[note_id] == 'tail'
        }
        for note_id, lane, crossing in crossings:
            matches = terminal_matches.get(note_id, [])
            if (len(matches) != 1
                    or sum(matches[0] in other for other in terminal_matches.values()) != 1):
                continue
            state = self.active.pop(matches[0])
            end = max(crossing + self.tail_release, state.get('last_move', state['started_at']))
            transitions.append(('hold-up', state['token'], lane, end))
        candidates = {i: [p for p in positions if abs(p - s['position']) <= .9]
                      for i, s in self.active.items()}
        for identity, state in self.active.items():
            matches = candidates[identity]
            if len(matches) == 1 and sum(matches[0] in c for c in candidates.values()) == 1:
                position = max(0., min(6., matches[0]))
                state['position'], state['gap_start'] = position, None
                stamp = max(state['started_at'], state.get('last_move', 0), movement_time)
                state['last_move'] = stamp
                transitions.append(('hold-move', state['token'], position, stamp))
            elif matches or now < state.get('flick_pending_until', 0):
                state['gap_start'] = None  # ambiguous evidence must not release or swap identities
            elif state['gap_start'] is None:
                state['gap_start'] = movement_time
        for note_id, lane, crossing in crossings:
            role = roles[note_id]
            if role == 'tail':
                # An unmatched/ambiguous terminal face is never a new DOWN.
                continue
            related = [s for s in self.active.values() if abs(s['position'] - lane) <= .8]
            if related and role != 'head':
                if len(related) == 1:
                    related[0]['last_node'] = crossing
                    related[0]['gap_start'] = None
                continue
            if role == 'middle':
                # A checkpoint without a matching finger cannot start a slide.
                continue
            self.sequence += 1
            token = f'TS{self.sequence}'
            self.active[self.sequence] = dict(token=token, position=float(lane), lane=lane,
                keys={lane: token}, last_node=crossing, gap_start=None, started_at=crossing)
            transitions.append(('hold-down', token, lane, crossing))
        # Reserve real connected flick tails before applying the gap fallback,
        # but only after confirmed ordinary tails have retired their identities.
        ordinary, tails = (list(flick_events), []) if flick_tracker is None else self.flick_tails(
            flick_tracker, flick_events, now)
        for identity, state in list(self.active.items()):
            gap = state['gap_start']
            if (gap is not None and movement_time - gap >= self.gap
                    and now >= state.get('flick_pending_until', 0)):
                end = max(gap, state['last_node'] + self.tail_release, state.get('last_move', 0))
                transitions.append(('hold-up', state['token'], state['position'], end))
                del self.active[identity]
        return transitions, ordinary, tails


class TouchScheduler(TapScheduler):
    """One timed queue for all fingers; gestures never sleep on the sender thread."""
    FLICK_RELEASE_DWELL = 0.018  # >=1 60Hz frame after final move before UP
    FLICK_STAGGER = 0.002        # distinct Android uptimeMillis for chord flicks

    def __init__(self, *args, flick_duration_ms=60, flick_distance=120, **kwargs):
        self.flick_duration = flick_duration_ms / 1000
        self.flick_distance = flick_distance
        self.flicking = set()
        self.pending_tail_flicks = set()
        self._last_touch_down = 0.0
        super().__init__(*args, **kwargs)

    def push(self, due, action, payload, token, offset=None):
        self.sequence += 1
        if offset is not None:
            self.event_offsets[self.sequence] = offset
        heapq.heappush(self.queue, (due, self.sequence, action, payload, token))
        self.condition.notify()

    def schedule(self, note_id, lane, deadline, release_token=None):
        with self.condition:
            token = f'T{note_id}'
            due, offset = self._apply_offset(deadline)
            self.push(due, 'tap', lane, token, offset=offset)

    def schedule_hold(self, action, token, lane, deadline, final=True, offset_bounds=None):
        if action not in ('hold-down', 'hold-move', 'hold-up'):
            raise ValueError('触摸模式不允许键盘换轨动作')
        with self.condition:
            if action in ('hold-up', 'hold-move') and token in self.pending_tail_flicks:
                return
            is_new = token not in self.hold_offsets
            if is_new:
                self.hold_offsets[token] = self.jitter.sample_ms() if self.jitter else 0.0
            due, offset = self._apply_offset(deadline, self.hold_offsets[token], offset_bounds, record=is_new)
            self.push(due, action, lane, token, offset=None if action == 'hold-move' else offset)
            if action == 'hold-up':
                self.hold_offsets.pop(token, None)

    def schedule_flick(self, note_id, lane, deadline):
        with self.condition:
            token = f'F{note_id}'
            due, offset = self._apply_offset(deadline, offset=0.0, record=False)
            self.push(due, 'flick', lane, token, offset=offset)

    def schedule_flick_tail(self, note_id, lane, deadline, keys, release_ms=30, offset_bounds=None):
        if len(keys) != 1:
            raise ValueError('触摸长押尾必须对应唯一触点')
        token = next(iter(keys.values()))
        with self.condition:
            if token in self.pending_tail_flicks:
                return
            self.pending_tail_flicks.add(token)
            # A confirmed flick tail owns the normal release of this contact.
            # Keep the watchdog and every other finger's events intact.
            kept = []
            for event in self.queue:
                if event[4] == token and event[2] == 'hold-up':
                    self.event_offsets.pop(event[1], None)
                else:
                    kept.append(event)
            self.queue = kept
            heapq.heapify(self.queue)
            self.hold_offsets.pop(token, None)
            due, offset = self._apply_offset(deadline, 0.0, offset_bounds, record=False)
            self.push(due, 'tail-flick', lane, token, offset=offset)
            if self.key_log:
                self.log(f'[tail-plan] note=F{note_id} hold={token} lane={lane} '
                         f'due={due:.6f} offset={(due-deadline)*1000:+.1f}ms')

    def cancel(self):
        with self.condition:
            self.queue.clear()
            self.hold_offsets.clear()
            self.event_offsets.clear()
            self.pending_tail_flicks.clear()
            for token in self.pressed:
                self.push(time.perf_counter(), 'up', None, token)

    def adjust_delay(self, delta_ms):
        with self.condition:
            self.queue = [(due + delta_ms / 1000 if action in
                           ('tap', 'hold-down', 'hold-move', 'hold-up', 'flick', 'tail-flick') else due,
                           seq, action, payload, token) for due, seq, action, payload, token in self.queue
                          if action != 'check-taps']
            heapq.heapify(self.queue)
            self.condition.notify()

    def start_flick(self, token, now):
        self.flicking.add(token)
        # Any earlier slide samples must not overwrite the flick movement.
        point = self.keyboard.touch.active[self.keyboard.tokens[token]] if self.enabled else (0, 200)
        distance = self.flick_distance * (self.keyboard.touch.height / 900 if self.enabled else 1)
        target_y = max(0, round(point[1] - distance))
        steps = max(2, round(self.flick_duration * 120))
        for step in range(1, steps + 1):
            target = (point[0], round(point[1] + (target_y - point[1]) * step / steps))
            self.push(now + self.flick_duration * step / steps, 'flick-move', target, token)
        # Keep the finger down briefly at the flick endpoint so Android/Unity
        # always observes the final Moved frame before Ended on multi-touch chords.
        self.push(now + self.flick_duration + self.FLICK_RELEASE_DWELL, 'up', None, token)

    def align_contact(self, token, lane):
        """Reach the known endpoint using the same pointer before UP/flick."""
        if self.enabled:
            target = self.keyboard.point(lane)
            current = self.keyboard.touch.active[self.keyboard.tokens[token]]
            if current != target:
                self.keyboard.move(token, target)

    def run(self):
        try:
            while True:
                with self.condition:
                    if self.stopping:
                        break
                    if not self.queue:
                        self.condition.wait()
                        continue
                    if self._wait_until(self.queue[0][0]):
                        continue
                    due, seq, action, payload, token = heapq.heappop(self.queue)
                    offset = self.event_offsets.pop(seq, None)
                    if action == 'check-taps':
                        self._check_taps(*payload)
                        continue
                    now = time.perf_counter()
                    report = (self.key_log or not self.enabled) and action not in ('hold-move', 'flick-move')
                    contact = ''
                    if action in ('up', 'hold-up', 'safety-up'):
                        if token not in self.pressed:
                            continue
                        if action == 'hold-up':
                            if token in self.pending_tail_flicks:
                                continue
                            self.align_contact(token, payload)
                        if self.enabled:
                            if report:
                                pointer = self.keyboard.tokens[token]
                                x, y = self.keyboard.touch.active[pointer]
                                contact = f' pointer={pointer} x={x} y={y}'
                            self.keyboard.up(token)
                        del self.pressed[token]
                        self.flicking.discard(token)
                        self.pending_tail_flicks.discard(token)
                    else:
                        if self.enabled and not self.keyboard.focused(self.hwnd):
                            self.cancel()
                            continue
                        if action in ('flick', 'tail-flick') and now - self._last_touch_down < self.FLICK_STAGGER:
                            # Avoid same-millisecond multi-pointer DOWN/MOVE/UP bursts
                            # in scrcpy/Android InputDispatcher on chord flicks.
                            self.push(self._last_touch_down + self.FLICK_STAGGER, action, payload, token, offset=offset)
                            continue
                        if action in ('tap', 'hold-down', 'flick'):
                            if now - due > .1:
                                self.skipped_expired += 1
                                continue
                            if self.enabled:
                                self.keyboard.down(token, payload)
                            self._last_touch_down = now
                            self.pressed[token] = payload
                            if action == 'tap':
                                self.push(now + self.hold, 'up', None, token)
                            elif action == 'hold-down':
                                self.push(now + self.max_hold, 'safety-up', None, token)
                            else:
                                self.start_flick(token, now)
                        elif token not in self.pressed:
                            if action == 'tail-flick':
                                self.pending_tail_flicks.discard(token)
                                self.log(f'[touch-skip] note={token} action=tail-flick reason=missing-contact')
                            continue  # missing/expired head: never create a replacement finger
                        elif action == 'tail-flick':
                            self._last_touch_down = now
                            self.align_contact(token, payload)
                            self.start_flick(token, now)
                        elif action == 'hold-move':
                            if token in self.flicking:
                                continue
                            if self.enabled:
                                self.keyboard.move(token, self.keyboard.point(payload))
                        elif action == 'flick-move' and self.enabled:
                            self.keyboard.move(token, payload)
                    self.send_late.append(max(0, (time.perf_counter() - due) * 1000))
                    if report:
                        if self.enabled and not contact:
                            pointer = self.keyboard.tokens[token]
                            x, y = self.keyboard.touch.active[pointer]
                            contact = f' pointer={pointer} x={x} y={y}'
                        lane = f' target_lane={payload:g}' if isinstance(payload, (int, float)) else ''
                        offset_tag = '' if offset is None else f' offset={offset:+.1f}ms'
                        self.log(f'[{"touch-sent" if self.enabled else "dry-run"}] note={token} action={action} '
                                 f'late={max(0, (now-due)*1000):.1f}ms{offset_tag} '
                                 f'due_ms={(due-self.log.origin)*1000:.3f}{lane}{contact}')
        except Exception as exc:
            self.error = str(exc)
            self.log(f'[touch-error] {exc}')
        finally:
            if self.enabled:
                self.keyboard.release_all()
            self.pressed.clear()
            self.pending_tail_flicks.clear()
            self._timer.stop()


@contextmanager
def open_touch_output(args, focus):
    server = Path(args.touch_server)
    if not server.is_file():
        raise RuntimeError(f'找不到 scrcpy 3.3.3 服务端: {server}')
    if server.suffix.lower() == '.exe':
        raise RuntimeError('touch-server 需要 scrcpy-server，不是 scrcpy.exe')
    adb = Adb(args.adb_path, args.adb_serial)
    print(adb.run('connect', args.adb_serial, device=False))
    if adb.run('get-state') != 'device':
        raise RuntimeError('ADB 设备未就绪')
    print('[touch-device]', adb.run('shell', 'getprop', 'ro.product.model'))
    print('[touch-size]', args.touch_size, '；请确认与 Android 当前横屏尺寸一致，运行中不要旋转')
    with connection(adb, server) as sock:
        sock.settimeout(.25)
        backend = LaneTouchOutput(sock, args.touch_size, args.key_x, args.judgment_y, focus)
        try:
            yield backend
        finally:
            backend.release_all()
