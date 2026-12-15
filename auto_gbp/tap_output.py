"""Blue-note crossing tracker and timed, opt-in Windows keyboard output."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import heapq
import sys
import threading
import time
import math
import random
from collections import deque
from statistics import median
from statistics import NormalDist
from .geometry import DEFAULT_SPAWN_Y, DEFAULT_VANISHING_Y, LaneGeometry, lane_projection
from .runtime_log import AsyncLog


class _WinTimerResolution:
    """Request 1ms Windows multimedia timer resolution while active."""
    def __init__(self, period_ms: int = 1):
        self.period_ms = period_ms
        self.winmm = None
        self.active = False

    def start(self):
        if sys.platform != 'win32' or self.active:
            return
        try:
            self.winmm = ctypes.WinDLL('winmm')
            if self.winmm.timeBeginPeriod(self.period_ms) == 0:
                self.active = True
        except OSError:
            self.winmm = None

    def stop(self):
        if self.active and self.winmm is not None:
            try:
                self.winmm.timeEndPeriod(self.period_ms)
            except OSError:
                pass
            self.active = False


class CrossingTracker:
    """One identity through both lines. All event stamps refer to the first."""
    STALL = .12

    def __init__(self, spacing=43.0, match_distance=55.0, *, confirmation_y=0,
                 delay_ms=350, predict_taps=False):
        self.spacing = spacing
        self.vanishing_y = DEFAULT_VANISHING_Y
        self.spawn_y = DEFAULT_SPAWN_Y
        self.match_distance = match_distance
        self.tracks = []
        self.next_id = 1
        self.last_frame = None
        self.confirmation_y = confirmation_y
        self.predict_taps = predict_taps
        self.set_delay(delay_ms)
        self.transits = deque(maxlen=15)
        self.transit = 0.
        self.lock = threading.Lock()

    def set_delay(self, delay_ms):
        self.budget = max(0., delay_ms / 1000 - .025)

    def _motion(self, track, y, now, line):
        """Fit GBP exponential approach log(y - spawn_y) over recent frames."""
        history = track.setdefault('history', [])
        spawn = self.spawn_y
        use_exp = y > spawn + 1 and line > spawn + 1
        origin = self.vanishing_y
        if history and (now - history[-1][0] > .065 or y < track['y'] - 2 or history[-1][2] != use_exp):
            history.clear()
        coord = math.log(y - spawn) if use_exp else 1 / (y - origin)
        history.append((now, coord, use_exp))
        del history[:-7]
        track.pop('eta', None)
        elapsed = now - history[0][0]
        if len(history) < 3 or elapsed < .028:
            return
        if use_exp:
            speed = (history[-1][1] - history[0][1]) / elapsed
            if speed <= 0 or history[-1][1] - history[0][1] < .05:
                return
            if any(abs((u - history[-1][1]) / speed - (t - now)) > .018 for t, u, _ in history):
                return
            track['exp_speed'] = speed
            track['speed'] = (1 / (track['y'] - origin) - 1 / (y - origin)) / max(now - track['time'], 1e-6) if y > track['y'] else track.get('speed', 0)
            track['eta'] = now + (math.log(line - spawn) - history[-1][1]) / speed
        else:
            speed = (history[0][1] - history[-1][1]) / elapsed
            if speed <= 0 or history[0][1] < history[-1][1] * 1.06:
                return
            if any(abs((d - history[-1][1]) / speed - (now - t)) > .018 for t, d, _ in history):
                return
            track['speed'] = speed
            track['eta'] = now + (history[-1][1] - 1 / (line - origin)) / speed

    def _finish(self, track, stamp, events, reason):
        events.append((track['id'], track['lane'], stamp))
        track.update(fired=True, decision=reason)
        track.pop('pending', None)

    def _estimate_transit(self, track, line):
        # Bootstrap the first slide when its head crossed during a stall.
        # Measured line-to-line times supersede this estimate.
        if self.transits:
            return
        if track.get('exp_speed', 0) > 0 and line > self.spawn_y + 1 and self.confirmation_y > self.spawn_y + 1:
            distance = math.log((self.confirmation_y - self.spawn_y) / (line - self.spawn_y))
            self.transit = min(.16, distance / track['exp_speed'])
        elif track.get('speed', 0) > 0:
            distance = 1 / (line - self.vanishing_y) - 1 / (self.confirmation_y - self.vanishing_y)
            self.transit = min(.16, distance / track['speed'])

    def stalled_taps(self, frame, now):
        """In a capture stall the scheduler can still meet a known tap deadline."""
        with self.lock:
            if (not self.confirmation_y or not self.predict_taps or frame != self.last_frame
                    or now < frame + self.STALL or now - frame > .20):
                return []
            events = []
            active = [t for t in self.tracks if not t['fired'] and t['time'] == frame]
            for track in active:
                stamp = track.get('pending')
                if stamp is None:
                    stamp = track.get('eta')
                    if (stamp is None or not frame < stamp <= frame + self.STALL
                            or sum(t['lane'] == track['lane'] for t in active) != 1):
                        continue
                elif not track.get('strong'):
                    continue
                if now - stamp <= self.budget:
                    self._finish(track, stamp, events, 'stall')
            return events

    def stationary_tails(self, now, lanes):
        """A stable tail at line one and an aligned held ribbon at line two."""
        events = []
        for track in self.tracks:
            if (track['lane'] in lanes and track['time'] == now and 'pending' in track
                    and track['green_role'] == 'tail' and track['role_frames'] >= 3
                    and track['strong'] and now - track['pending'] <= self.budget
                    and not any(t is not track and t['lane'] == track['lane'] and
                                'pending' in t for t in self.tracks)):
                self._finish(track, track['pending'], events, 'stationary-tail')
        return events

    def _resolve(self, tracks, now, line, events, ribbon):
        stalled = self.last_frame is not None and .075 <= now - self.last_frame < .25
        for track in tracks:
            if track['fired']:
                continue
            stamp = track.get('pending')
            if stamp is not None:
                # A short dropout after an observed crossing must not erase it.
                # Never use a stale isolated face as a delayed confirmation.
                if (now - stamp >= min(.16, self.budget) or now - track['time'] >= .045):
                    if now - stamp <= self.budget + .025 and track.get('strong'):
                        self._estimate_transit(track, line)
                        self._finish(track, stamp, events, 'first-line')
                    elif now - stamp > self.budget + .025:
                        track['fired'] = True
                continue
            eta = track.get('eta')
            if 'reacquire' in track:
                # After a long capture gap, the first line may have passed
                # unseen. Require motion on 3+ new frames through line two.
                start = track['reacquire']
                if now - start > .105:
                    track['fired'] = True
                elif (track['time'] == now and track['y'] >= self.confirmation_y
                      and eta is not None and 0 <= start - eta <= .10
                      and now - eta <= min(.16, self.budget)
                      and (self.predict_taps or (ribbon and track.get('stable_role') == 'head'))):
                    self._finish(track, eta, events, 'second-line')
                    self._estimate_transit(track, line)
                continue
            # A faded tail can disappear just above the first line. Only use
            # its short extrapolation if the far ribbon has disappeared too.
            lane = track['lane']
            if (ribbon and not ribbon[lane] and track['green_role'] == 'tail'
                    and track['role_frames'] >= 3 and eta is not None
                    and 0 < eta - track['time'] <= .060 and eta <= now
                    and .045 <= now - track['time'] <= .095
                    and not any(t is not track and t['lane'] == lane and t['time'] == now
                                and t['green_role'] == 'tail' for t in tracks)):
                self._finish(track, eta, events, 'faded-tail')
                continue
            if (not stalled or eta is None
                    or track['time'] != self.last_frame or track['y'] >= line
                    or not 0 < eta - track['time'] <= .16
                    or not 0 <= now - eta <= self.budget):
                continue
            # A missing green head needs independent evidence on the far line.
            # A later tail may follow in the same lane, but never guess between heads.
            if not self.predict_taps:
                if (not ribbon or not ribbon[track['lane']] or track.get('stable_role') != 'head'
                        or track['green_role'] != 'head' or track['role_frames'] < 3):
                    continue
            if any(t is not track and t['lane'] == track['lane'] and not t['fired']
                   and t['time'] >= self.last_frame and (self.predict_taps or t['green_role'] != 'tail')
                   for t in tracks):
                continue
            self._estimate_transit(track, line)
            self._finish(track, eta, events, 'predicted-gap')

    def _gap_match(self, tracks, used, lane, line, y, timestamp):
        """Bridge a short capture stall, never an isolated below-line detection."""
        if self.last_frame is None or y < line:
            return []
        gap = timestamp - self.last_frame
        if not .075 <= gap <= (.249 if self.confirmation_y else .2):
            return []
        matches = []
        for i, track in enumerate(tracks):
            before = track['y']
            if (i in used or track['lane'] != lane or track['fired']
                    or track['time'] != self.last_frame or not 0 < before < (self.confirmation_y or line)
                    or y - before > 2 * self.match_distance):
                continue
            # Reciprocal depth changes approximately linearly. Require motion
            # into the line before the stall and a compatible speed across it.
            speed = track.get('speed', 0)
            origin = self.vanishing_y if self.confirmation_y else 0.
            observed = (1 / (before - origin) - 1 / (y - origin)) / gap
            if speed > 0 and .55 * speed <= observed <= 1.8 * speed:
                matches.append((y - before, i, track))
        return matches if len(matches) == 1 else []

    def update(self, notes, width, height, line_y, timestamp, arrival_y=None, *, ribbon=None):
        with self.lock:
            return self._update(notes, width, height, line_y, timestamp, arrival_y, ribbon)

    def _update(self, notes, width, height, line_y, timestamp, arrival_y, ribbon):
        sx, sy = width / 1600, height / 900
        line = line_y / sy
        geometry = LaneGeometry(line, self.spacing, self.vanishing_y)
        tracks = [t for t in self.tracks if timestamp - t["time"] < 0.25]
        used = set()
        events = []
        for note in sorted(notes, key=lambda n: n["center_y"], reverse=True):
            x, y = note["center_x"] / sx, note["center_y"] / sy
            if y <= self.vanishing_y:
                continue
            lane_float = geometry.lane(x, y)
            lane = round(lane_float)
            if not 0 <= lane < 7 or abs(lane_float - lane) > 0.48:
                continue
            candidates = [(abs(y - t["y"]), i, t) for i, t in enumerate(tracks)
                          if i not in used and t["lane"] == lane
                          and timestamp - t["time"] <= .12
                          and -8 <= y - t["y"] <= self.match_distance]
            recovered = False
            if not candidates and arrival_y is None:
                candidates = self._gap_match(tracks, used, lane, line, y, timestamp)
                recovered = bool(candidates)
            if candidates:
                _, index, track = min(candidates, key=lambda item: item[0])
                used.add(index)
                dt = timestamp - track['time']
                prev_time = track.get('pos_time', track['time'])
                span = max(timestamp - prev_time, 1e-6)
                origin = self.vanishing_y if self.confirmation_y else 0.
                if not track["fired"] and track["y"] < line <= y:
                    fraction = (line - track["y"]) / max(y - track["y"], 1e-6)
                    if recovered or (self.confirmation_y and span > .045):
                        if self.confirmation_y and track["y"] > self.spawn_y + 1:
                            denom = math.log((y - self.spawn_y) / (track["y"] - self.spawn_y))
                            fraction = math.log((line - self.spawn_y) / (track["y"] - self.spawn_y)) / max(denom, 1e-6)
                        else:
                            fraction *= (y - origin) / (line - origin)
                    crossing_time = prev_time + fraction * (timestamp - prev_time)
                    if arrival_y is not None:
                        velocity = (y - track["y"]) / span
                        crossing_time += (arrival_y / sy - line) / max(velocity, 1e-6)
                    if self.confirmation_y:
                        track.setdefault('pending', crossing_time)
                        track['strong'] = recovered or 'eta' in track
                    else:
                        self._finish(track, crossing_time, events, 'single')
                if 'pending' in track and track['y'] < self.confirmation_y <= y:
                    first = track['pending']
                    if track['y'] > self.spawn_y + 1:
                        denom = math.log((y - self.spawn_y) / (track['y'] - self.spawn_y))
                        fraction = math.log((self.confirmation_y - self.spawn_y) / (track['y'] - self.spawn_y)) / max(denom, 1e-6)
                        second = prev_time + span * fraction
                    else:
                        fraction = (self.confirmation_y - track['y']) / (y - track['y'])
                        second = prev_time + span * fraction * (y - origin) / (self.confirmation_y - origin)
                    if .008 <= second - first <= .20:
                        self.transits.append(second - first)
                        self.transit = median(self.transits)
                    if timestamp - first <= self.budget + .025:
                        self._finish(track, first, events, 'confirmed')
                    else:
                        track['fired'] = True
                track['speed'] = ((1 / (track['y'] - origin) - 1 / (y - origin)) / dt
                                  if 0 < dt <= .06 and origin < track['y'] < y else 0)
                if self.confirmation_y and not track['fired']:
                    self._motion(track, y, timestamp, line)
                    if 'pending' in track and 'eta' in track:
                        track['strong'] = True
                moved = y > track['y'] + 1e-6 or timestamp - prev_time > .04
                track.update(y=y, time=timestamp, pos_time=timestamp if moved else prev_time)
                track['green_below'] = track.get('green_below', False) or note.get('green_below', False)
            else:
                # Never backfill on initial startup, resume or a lone late face.
                tracks.append({"id": self.next_id, "lane": lane, "y": y,
                               "time": timestamp, "fired": y >= line,
                               "green_below": note.get('green_below', False)})
                used.add(len(tracks) - 1)
                self.next_id += 1
                track = tracks[-1]
                if (line <= y < self.confirmation_y and self.last_frame is not None
                        and .25 <= timestamp - self.last_frame <= .65
                        and (self.predict_taps or note.get('green_role') == 'head')):
                    track.update(reacquire=timestamp, fired=False)
                if self.confirmation_y and not track['fired']:
                    self._motion(track, y, timestamp, line)
            # Consecutive evidence avoids turning one occluded middle node
            # into a tail. Do not retain an old tail label through uncertainty.
            role = note.get('green_role', 'unknown')
            track['role_frames'] = track.get('role_frames', 0) + 1 if track.get('green_role') == role else 1
            track['green_role'] = role
            if self.confirmation_y and role != 'unknown' and track['role_frames'] >= 2:
                track['stable_role'] = role
        if self.confirmation_y:
            self._resolve(tracks, timestamp, line, events, ribbon)
            crossed = {identity for identity, _, _ in events}
            for track in tracks:
                if track['id'] in crossed and track.get('stable_role') and track['green_role'] == 'unknown':
                    track.update(green_role=track['stable_role'], role_frames=2)
        self.tracks = tracks
        self.last_frame = timestamp
        return events


class DelayEstimator:
    """Conservative same-lane pairing; ambiguous or implausible matches are dropped."""
    def __init__(self, expected_ms=1000, tolerance_ms=250):
        self.expected_ms, self.tolerance_ms = expected_ms, tolerance_ms
        self.pending = [[] for _ in range(7)]
        self.samples = deque(maxlen=31)

    def add_top(self, events):
        for note_id, lane, timestamp in events:
            self.pending[lane].append((note_id, timestamp))

    def add_bottom(self, events):
        measured = []
        for _, lane, timestamp in events:
            candidates = [(note_id, top, (timestamp - top) * 1000)
                          for note_id, top in self.pending[lane]
                          if abs((timestamp - top) * 1000 - self.expected_ms) <= self.tolerance_ms]
            self.pending[lane] = [(note_id, top) for note_id, top in self.pending[lane]
                                  if (timestamp - top) * 1000 < self.expected_ms + self.tolerance_ms]
            if len(candidates) != 1:
                continue
            note_id, top, delay = candidates[0]
            self.pending[lane] = [item for item in self.pending[lane] if item[0] != note_id]
            self.samples.append(delay)
            measured.append((lane, delay))
        return measured

    def expire(self, now):
        for lane in range(7):
            self.pending[lane] = [(i, t) for i, t in self.pending[lane]
                                  if (now - t) * 1000 <= self.expected_ms + self.tolerance_ms]

    def summary(self):
        if not self.samples:
            return "travel:waiting"
        value = median(self.samples)
        mad = median(abs(s - value) for s in self.samples)
        return f"travel~{value:.0f}ms MAD:{mad:.0f} n:{len(self.samples)}"


class FlickTailMixin:
    def flick_tails(self, tracker, events, now):
        """Reserve visible connected tails before gap detection; consume once."""
        tails, ordinary = [], []
        associations = {}
        crossing_ids = {event[0] for event in events}
        crossing_times = {note_id: crossed for note_id, _, crossed in events}
        # Only the nearest pending tail may own each hold. A later connected
        # flick in the same lane belongs to a later note, not a competing tail
        # of the current hold. Prefer crossing events over future observations.
        claimed = set()
        for track in sorted(tracker.tracks, key=lambda t: (t['id'] in crossing_ids, t['y']), reverse=True):
            # A crossed/stale tail must not keep postponing another hold's end.
            if (not track.get('green_below') or now - track['time'] > .12
                    or (track['fired'] and track['id'] not in crossing_ids)):
                continue
            lane = track['lane']
            matches = [
                (abs(state['position'] - lane) if 'position' in state else 0., identity, state)
                for identity, state in self.active.items()
                if identity not in claimed
                and (abs(state['position'] - lane) <= .8 if 'position' in state else identity == lane)
                and state.get('started_at', float('-inf')) <= crossing_times.get(track['id'], now)
            ]
            matches.sort(key=lambda item: item[0])
            chosen = None
            if len(matches) == 1:
                chosen = matches[0][1:]
            elif len(matches) >= 2 and matches[0][0] <= .35 and matches[1][0] - matches[0][0] >= .40:
                chosen = matches[0][1:]
            if chosen is not None:
                identity, state = chosen
                claimed.add(identity)
                associations[track['id']] = identity
                if state.get('flick_pending_id') != track['id']:
                    state['flick_pending_id'] = track['id']
                    state['flick_pending_until'] = track['time'] + self.flick_guard
        # Do not attach two simultaneous tails to the same hold.
        for note_id, lane, crossing in events:
            identity = associations.get(note_id)
            if identity is None or list(associations.values()).count(identity) != 1:
                ordinary.append((note_id, lane, crossing))
                continue
            state = self.active.pop(identity, None)
            if state is None:
                continue
            keys = state.get('keys', {identity: state['token']})
            tails.append((note_id, lane, crossing, dict(keys)))
        return ordinary, tails


class GreenHoldController(FlickTailMixin):
    """Same-lane prototype: node crossing starts, sustained ribbon gap ends.

    This does not classify hold endpoints semantically or follow lane changes.
    """
    def __init__(self, spacing=43, gap_ms=60, tail_release_ms=0, flick_guard_ms=250):
        self.tracker = CrossingTracker(spacing)
        self.gap = gap_ms / 1000
        self.tail_release = tail_release_ms / 1000
        self.flick_guard = flick_guard_ms / 1000
        self.active = {}
        self.sequence = 0

    def update(self, nodes, ribbon, width, height, line_y, now):
        events = self.tracker.update(nodes, width, height, line_y, now, ribbon=ribbon)
        movement_time = now - self.tracker.transit
        transitions = []
        roles = {t['id']: t['green_role'] for t in self.tracker.tracks if t['role_frames'] >= 2}
        for note_id, lane, crossing in events:
            if lane not in self.active:
                if roles.get(note_id) in ('middle', 'tail'):
                    continue
                self.sequence += 1
                token = f"H{self.sequence}"
                self.active[lane] = {"token": token, "last_node": crossing, "gap_start": None}
                transitions.append(("hold-down", token, lane, crossing))
            else:
                self.active[lane]["last_node"] = crossing
        for lane, state in list(self.active.items()):
            if ribbon[lane] or now < state.get('flick_pending_until', 0):
                state["gap_start"] = None
            elif state["gap_start"] is None:
                state["gap_start"] = movement_time
            elif movement_time - state["gap_start"] >= self.gap:
                tail = state["last_node"]
                # Never backdate release before the first missing frame.
                end = max(tail, state["gap_start"]) + self.tail_release
                transitions.append(("hold-up", state["token"], lane, end))
                del self.active[lane]
        return transitions


class SlidingHoldController(FlickTailMixin):
    """Hold an adjacent lane pair until the slide tail.

    Parallel ambiguous/merged ribbons are not guessed. Position is in lane units.
    """
    def __init__(self, spacing=43, gap_ms=60, overlap_ms=30, tail_release_ms=0, flick_guard_ms=250):
        self.tracker = CrossingTracker(spacing)
        self.gap = gap_ms / 1000
        self.overlap = overlap_ms / 1000
        self.flick_guard = flick_guard_ms / 1000
        self.tail_release = tail_release_ms / 1000
        self.active = {}
        self.sequence = 0

    def detach_spare_key(self, lane):
        """Give an obsolete retained lane to a new tap without releasing the path."""
        for state in self.active.values():
            if (lane in state['keys'] and lane != state['lane']
                    and abs(state['position'] - lane) >= .65):
                return state['keys'].pop(lane)
        return None

    def update(self, nodes, ribbon, width, height, line_y, now, positions=None):
        positions = list(positions or [])
        crossings = self.tracker.update(nodes, width, height, line_y, now, ribbon=ribbon)
        movement_time = now - self.tracker.transit
        transitions = []
        claimed = set()
        occupied = {lane for state in self.active.values() for lane in state['keys']}
        # Only mutually unique matches can migrate. This avoids connecting one
        # hold to an unrelated neighbour when two ribbons converge or overlap.
        candidates = {identity: [i for i, p in enumerate(positions)
                                 if abs(p - state['position']) <= .9]
                      for identity, state in self.active.items()}
        for identity, state in list(self.active.items()):
            matches = candidates[identity]
            if len(matches) == 1 and sum(matches[0] in c for c in candidates.values()) == 1:
                index = matches[0]
                claimed.add(index)
                position = positions[index]
                state['position'] = position
                state['gap_start'] = None
            elif matches:
                # Ambiguous evidence is not proof of a tail. Retain state until
                # separation; scheduler watchdog still protects stuck keys.
                claimed.update(matches)
                state['gap_start'] = None
            elif now < state.get('flick_pending_until', 0):
                state['gap_start'] = None
            elif state['gap_start'] is None:
                state['gap_start'] = movement_time

        tracks = {track['id']: track for track in self.tracker.tracks}
        for note_id, lane, crossing in crossings:
            track = tracks[note_id]
            is_tail = track.get('green_role') == 'tail' and track.get('role_frames', 0) >= 2
            related = [s for s in self.active.values() if s['lane'] == lane
                       or abs(s['position'] - lane) <= .8]
            if related:
                if len(related) == 1:
                    state = related[0]
                    state['last_node'] = crossing
                    state['gap_start'] = None
                    if is_tail:
                        # A terminal face can project into an adjacent lane on
                        # long ribbons. Keep existing key ownership; sustained
                        # ribbon absence still confirms release as before.
                        continue
                    # Ribbon movement only associates a path. A checkpoint face
                    # crossing the observation line determines the handoff time.
                    if lane in state['keys']:
                        state['lane'] = lane
                    elif lane not in occupied:
                        old_lane, old_token = state['lane'], state['token']
                        state['generation'] += 1
                        identity = old_token.split(':')[0]
                        state['token'] = f"{identity}:{state['generation']}"
                        state['lane'] = lane
                        occupied.add(lane)
                        transitions.append(('hold-down', state['token'], lane, crossing))
                        # Retain only a pair of adjacent lanes. Wider movement
                        # keeps the previous overlapping-handoff behaviour.
                        if max(*state['keys'], lane) - min(*state['keys'], lane) > 1:
                            for held_lane, held_token in state['keys'].items():
                                transitions.append(('handoff-up', held_token, held_lane, crossing + self.overlap))
                                occupied.discard(held_lane)
                            state['keys'].clear()
                        state['keys'][lane] = state['token']
                continue
            if is_tail or (track['green_role'] == 'middle' and track['role_frames'] >= 2):
                # Orphaned terminal faces and checkpoints cannot start a slide.
                continue
            self.sequence += 1
            token = f'S{self.sequence}:0'
            available = [p for i, p in enumerate(positions) if i not in claimed and abs(p - lane) <= .8]
            position = available[0] if len(available) == 1 else float(lane)
            self.active[self.sequence] = dict(token=token, generation=0, lane=lane,
                                             keys={lane: token},
                                             position=position, last_node=crossing,
                                             gap_start=None)
            transitions.append(('hold-down', token, lane, crossing))
        # Process this frame's crossings before confirming a gap: a visible
        # terminal/checkpoint crossing must never become a release + restart.
        for identity, state in list(self.active.items()):
            gap = state['gap_start']
            if gap is not None and movement_time - gap >= self.gap:
                end = max(state['last_node'], gap) + self.tail_release
                for held_lane, held_token in state['keys'].items():
                    transitions.append(('hold-up', held_token, held_lane, end))
                del self.active[identity]
        return transitions


class Keyboard:
    def __init__(self, input_mode="vk"):
        if input_mode not in ("scan", "vk"):
            raise ValueError("input_mode 必须为 scan 或 vk")
        self.input_mode = input_mode
        ulong_ptr = ctypes.c_size_t

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ulong_ptr)]

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ulong_ptr)]

        class UNION(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("data", UNION)]

        self.INPUT, self.KEYBDINPUT = INPUT, KEYBDINPUT
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.user.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self.user.SendInput.restype = wintypes.UINT
        self.user.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
        self.user.MapVirtualKeyW.restype = wintypes.UINT
        self.user.GetForegroundWindow.restype = wintypes.HWND
        self.user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user.GetAncestor.restype = wintypes.HWND

    def focused(self, hwnd):
        return self.user.GetAncestor(self.user.GetForegroundWindow(), 2) == self.user.GetAncestor(hwnd, 2)

    def send(self, key, up=False):
        event = self.INPUT()
        event.type = 1
        vk = ord(key.upper())
        scan = self.user.MapVirtualKeyW(vk, 0)
        if not scan:
            raise RuntimeError(f"无法获取 {key} 的扫描码")
        flags = 2 if up else 0
        if self.input_mode == "scan":
            flags |= 8  # KEYEVENTF_SCANCODE; wVk must be zero in this mode.
            vk = 0
        # Even virtual-key mode supplies a valid scan code for comparison.
        event.data.ki = self.KEYBDINPUT(vk, scan, flags, 0, 0)
        ctypes.set_last_error(0)
        if self.user.SendInput(1, ctypes.byref(event), ctypes.sizeof(event)) != 1:
            error = ctypes.get_last_error()
            raise RuntimeError(f"SendInput 失败：WinError={error} mode={self.input_mode}；请检查权限等级")


class NormalTimingOffset:
    """Normal timing error in ms, conditioned on the supplied Great window."""
    def __init__(self, seed=None, mean_ms=5, sigma_ms=21.5):
        if not math.isfinite(mean_ms) or not -83 <= mean_ms <= 100:
            raise ValueError('jitter-mean-ms 必须位于 [-83,100] 且为有限数')
        if not math.isfinite(sigma_ms) or sigma_ms < 0:
            raise ValueError('jitter-sigma-ms 必须为非负有限数')
        self.random = random.Random(seed)
        self.mean, self.sigma = mean_ms, sigma_ms
        self.normal = NormalDist(mean_ms, sigma_ms) if sigma_ms else None
        self.low = self.normal.cdf(-83) if self.normal else 0
        self.high = self.normal.cdf(100) if self.normal else 1
        if self.high - self.low < 1e-12:
            raise ValueError('jitter-sigma-ms 过大，无法可靠采样')

    def perfect_probability(self):
        if not self.normal:
            return float(-33 <= self.mean <= 50)
        return (self.normal.cdf(50) - self.normal.cdf(-33)) / (self.high - self.low)

    def sample_ms(self):
        if not self.normal:
            return self.mean
        probability = self.low + self.random.random() * (self.high - self.low)
        probability = min(math.nextafter(1., 0.), max(math.nextafter(0., 1.), probability))
        return max(-83., min(100., self.normal.inv_cdf(probability)))


class TapScheduler:
    def __init__(self, hwnd, enabled=False, hold_ms=30, key_log=False, input_mode="vk", max_hold_ms=15000,
                 flick_hold_ms=30, timing_jitter=False, jitter_seed=None,
                 jitter_mean_ms=5, jitter_sigma_ms=21.5, output_backend=None):
        self.hwnd, self.enabled, self.hold = hwnd, enabled, hold_ms / 1000
        self.key_log = key_log
        self.max_hold = max_hold_ms / 1000
        self.flick_hold = flick_hold_ms / 1000
        self.jitter = NormalTimingOffset(jitter_seed, jitter_mean_ms, jitter_sigma_ms) if timing_jitter else None
        self.hold_offsets = {}
        self.event_offsets = {}
        self.applied_offsets = deque(maxlen=256)
        self.offset_samples = 0
        self.held = {}
        self.keyboard = (output_backend if output_backend is not None else Keyboard(input_mode)) if enabled else None
        self.condition = threading.Condition()
        self.queue = []
        self.sequence = 0
        self.stopping = False
        self.pressed = {}
        self.error = None
        self.log = AsyncLog()
        self.enqueue_late = deque(maxlen=256)
        self.send_late = deque(maxlen=256)
        self.skipped_held = 0
        self.skipped_expired = 0
        self._timer = _WinTimerResolution(1)
        self._timer.start()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def _wait_until(self, target):
        """Sleep with Condition.wait until ~3ms before target, then spin precisely."""
        wait = target - time.perf_counter()
        if wait <= 0:
            return False
        if wait > 0.003:
            self.condition.wait(wait - 0.0025)
            return True
        self.condition.release()
        try:
            while not self.stopping and time.perf_counter() < target:
                pass
        finally:
            self.condition.acquire()
        return True

    def watch_taps(self, tracker, captured, delay_ms):
        # At most one check per frame with live candidates. Superseded checks
        # are inert because stalled_taps verifies the capture timestamp.
        if not any(not t['fired'] and ('pending' in t or 'eta' in t) for t in tracker.tracks):
            return
        with self.condition:
            self.sequence += 1
            heapq.heappush(self.queue, (captured + tracker.STALL, self.sequence, 'check-taps',
                                        (tracker, captured, delay_ms), None))
            self.condition.notify()

    def _check_taps(self, tracker, captured, delay_ms):
        now = time.perf_counter()
        for note_id, lane, crossing in tracker.stalled_taps(captured, now):
            if crossing + delay_ms / 1000 >= now:
                self.schedule(note_id, lane, crossing + delay_ms / 1000)

    def schedule(self, note_id, lane, deadline, release_token=None):
        with self.condition:
            deadline, offset = self._apply_offset(deadline)
            if release_token is not None:
                # Release and tap have one deadline/offset and deterministic order.
                self.sequence += 1
                if offset is not None:
                    self.event_offsets[self.sequence] = offset
                heapq.heappush(self.queue, (deadline, self.sequence, 'handoff-up', 'asdfjkl'[lane], release_token))
            self.sequence += 1
            if offset is not None:
                self.event_offsets[self.sequence] = offset
            heapq.heappush(self.queue, (deadline, self.sequence, "down", "asdfjkl"[lane], note_id))
            self.condition.notify()

    def schedule_hold(self, action, token, lane, deadline, final=True, offset_bounds=None):
        if action not in ("hold-down", "hold-up", "handoff-up"):
            raise ValueError("非法长押动作")
        with self.condition:
            identity = str(token).split(':')[0]
            is_new = identity not in self.hold_offsets
            if is_new:
                self.hold_offsets[identity] = self.jitter.sample_ms() if self.jitter else 0.0
            deadline, offset = self._apply_offset(deadline, self.hold_offsets[identity], offset_bounds, record=is_new)
            if action == 'hold-up' and final:
                self.hold_offsets.pop(identity, None)
            self.sequence += 1
            if offset is not None:
                self.event_offsets[self.sequence] = offset
            heapq.heappush(self.queue, (deadline, self.sequence, action, "asdfjkl"[lane], token))
            self.condition.notify()

    def schedule_flick(self, note_id, lane, deadline):
        with self.condition:
            deadline, offset = self._apply_offset(deadline, offset=0.0, record=False)
            self.sequence += 1
            if offset is not None:
                self.event_offsets[self.sequence] = offset
            heapq.heappush(self.queue, (deadline, self.sequence, "flick-down", "qweruio"[lane], f"F{note_id}"))
            self.condition.notify()

    def schedule_flick_tail(self, note_id, lane, deadline, keys, release_ms=30, offset_bounds=None):
        """Queue tail and releases without jitter; retain the fixed late margin."""
        with self.condition:
            identity = next(iter(keys.values())).split(':')[0]
            self.hold_offsets.pop(identity, None)
            due, offset = self._apply_offset(deadline, 0.0, offset_bounds, record=False)
            self.sequence += 1
            if offset is not None:
                self.event_offsets[self.sequence] = offset
            heapq.heappush(self.queue, (due, self.sequence, 'flick-down', 'qweruio'[lane], f'FT{note_id}'))
            for held_lane, token in keys.items():
                self.sequence += 1
                if offset is not None:
                    self.event_offsets[self.sequence] = offset
                heapq.heappush(self.queue, (due + release_ms / 1000, self.sequence,
                                           'hold-up', 'asdfjkl'[held_lane], token))
            self.condition.notify()

    def _apply_offset(self, deadline, offset=None, offset_bounds=None, *, record=True):
        if offset is None:
            offset = self.jitter.sample_ms() if self.jitter else 0.0
        if self.jitter and offset_bounds is not None:
            offset = max(offset_bounds[0], min(offset_bounds[1], offset))
        due = deadline + offset / 1000
        self.enqueue_late.append(max(0, (time.perf_counter() - due) * 1000))
        if self.jitter and record:
            self.applied_offsets.append(offset)
            self.offset_samples += 1
        return due, (offset if self.jitter else None)

    def offset_deadline(self, deadline, token, offset=None, offset_bounds=None):
        due, _ = self._apply_offset(deadline, offset, offset_bounds, record=False)
        return due

    def timing_summary(self):
        with self.condition:
            enqueue, sent = list(self.enqueue_late), list(self.send_late)
            offsets, offset_count = list(self.applied_offsets), self.offset_samples
        def p95(values):
            return sorted(values)[min(len(values) - 1, int(len(values) * .95))] if values else 0
        summary = (f'enqueue-late-p95:{p95(enqueue):.1f}ms send-late-p95:{p95(sent):.1f}ms '
                   f'skip-held:{self.skipped_held} expired:{self.skipped_expired} log-dropped:{self.log.dropped}')
        if self.jitter:
            if offsets:
                avg = sum(offsets) / len(offsets)
                summary += f' offset:{avg:+.1f}ms[{min(offsets):+.0f}..{max(offsets):+.0f}](n={offset_count})'
            else:
                summary += ' offset:idle'
        return summary

    def cancel(self):
        with self.condition:
            self.queue.clear()
            self.hold_offsets.clear()
            self.event_offsets.clear()
            # Release events must survive cancellation.
            now = time.perf_counter()
            for key, token in self.pressed.items():
                self.sequence += 1
                heapq.heappush(self.queue, (now, self.sequence, "up", key, token))
            self.condition.notify()

    def adjust_delay(self, delta_ms):
        """Shift only pending key-down deadlines; preserve release times."""
        with self.condition:
            self.queue = [(due + delta_ms / 1000 if action in ("down", "hold-down", "hold-up", "handoff-up", "flick-down") else due,
                           sequence, action, key, token)
                          for due, sequence, action, key, token in self.queue if action != 'check-taps']
            heapq.heapify(self.queue)
            self.condition.notify()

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
                    due, seq, action, key, token = heapq.heappop(self.queue)
                    offset = self.event_offsets.pop(seq, None)
                    offset_tag = '' if offset is None else f' offset={offset:+.1f}ms'
                    if action == 'check-taps':
                        self._check_taps(*key)
                        continue
                    if action in ("up", "hold-up", "handoff-up", "safety-up"):
                        if not self.enabled:
                            if action in ("hold-up", "handoff-up"):
                                self.log(f"[dry-run] {action} note={token} key={key}{offset_tag}")
                            continue
                        if self.pressed.get(key) == token:
                            self.keyboard.send(key, up=True)
                            del self.pressed[key]
                            self.held.pop(key, None)
                            if action == "safety-up":
                                self.log(f"[hold-timeout] note={token} key={key} 强制释放")
                            if self.key_log:
                                self.log(f"[send-up] note={token} key={key} "
                                      f"late={max(0, (time.perf_counter() - due) * 1000):.1f}ms{offset_tag} action={action}", flush=True)
                        continue
                    late = (time.perf_counter() - due) * 1000
                    if not self.enabled:
                        self.send_late.append(max(0, late))
                        self.log(f"[dry-run] action={action} note={token} key={key} late={late:.1f}ms{offset_tag}")
                        continue
                    if not self.keyboard.focused(self.hwnd) or late > 100:
                        if late > 100:
                            self.skipped_expired += 1
                        self.log(f"[skip] note={token} key={key}: 未聚焦或过期")
                        continue
                    if key in self.held:
                        if action == 'hold-down' and str(token).startswith('S') and (
                                str(self.held[key]).split(':')[0] == str(token).split(':')[0]):
                            # Fast return before the previous overlap ended:
                            # keep the physical key down and transfer ownership.
                            self.pressed[key] = self.held[key] = token
                            self.sequence += 1
                            heapq.heappush(self.queue, (time.perf_counter() + self.max_hold,
                                                       self.sequence, 'safety-up', key, token))
                            if self.key_log:
                                self.log(f'[hold-transfer] note={token} key={key}')
                            continue
                        if self.key_log:
                            self.log(f"[skip-held] note={token} key={key}")
                        self.skipped_held += 1
                        continue
                    if key in self.pressed:
                        self.keyboard.send(key, up=True)
                        if self.key_log:
                            self.log(f"[send-up] note={self.pressed[key]} key={key} reason=retrigger")
                    self.keyboard.send(key)
                    self.send_late.append(max(0, (time.perf_counter() - due) * 1000))
                    if self.key_log:
                        self.log(f"[send-down] note={token} key={key} late={late:.1f}ms{offset_tag} action={action}")
                    self.pressed[key] = token
                    self.sequence += 1
                    if action == "hold-down":
                        self.held[key] = token
                        heapq.heappush(self.queue, (time.perf_counter() + self.max_hold,
                                                   self.sequence, "safety-up", key, token))
                    else:
                        duration = self.flick_hold if action == "flick-down" else self.hold
                        heapq.heappush(self.queue, (time.perf_counter() + duration,
                                                   self.sequence, "up", key, token))
        except Exception as exc:
            self.error = str(exc)
            self.log(f"[send-error] {exc}")
        finally:
            if self.keyboard:
                for key in list(self.pressed):
                    try:
                        self.keyboard.send(key, up=True)
                        if self.key_log:
                            self.log(f"[send-up] note={self.pressed[key]} key={key} reason=shutdown")
                    except Exception as exc:
                        self.log(f"[send-error] key={key} release failed: {exc}")
                self.pressed.clear()
            self._timer.stop()

    def close(self):
        with self.condition:
            self.stopping = True
            self.condition.notify()
        # The transport must remain open until all shutdown releases finish.
        self.thread.join()
        self._timer.stop()
        self.log.close()
