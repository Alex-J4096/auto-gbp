"""Replay saved frames using recorded time; export detections and controller decisions."""
from __future__ import annotations

import argparse
from collections import Counter
import importlib
from pathlib import Path
import time

import cv2
import numpy as np

from auto_gbp.detect_notes import analyze_frame, analyze_top_frame, read_image
from auto_gbp.geometry import frame_geometry
from auto_gbp.live_preview import make_tracker
from auto_gbp.tap_output import GreenHoldController, SlidingHoldController
from .common import SCHEMA, dump, finite_positive, frames, json_line, recording, runtime, settings_from


def builtin_detector(image, args, render=False):
    geom = frame_geometry(args, image.shape[1], image.shape[0])
    if args.region in ('top', 'bottom'):
        return analyze_top_frame(image, *geom.top_band, geom.observation_y, geom.judgment_y,
                                 render=render, green_holds=args.green_holds,
                                 lane_spacing=geom.pitch, flicks=args.flicks,
                                 vanishing_y=geom.origin, confirmation_y=geom.confirmation_y)
    result, artifacts = analyze_frame(image, render=render)
    if args.green_holds:
        support, _ = analyze_top_frame(image, *geom.top_band, geom.observation_y, geom.judgment_y,
                                        render=False, green_holds=True, lane_spacing=geom.pitch, vanishing_y=geom.origin)
        result.update({k: support[k] for k in ('green_positions', 'green_ribbon')})
    return result, artifacts


def serializable(value):
    if isinstance(value, dict):
        return {str(k): serializable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [serializable(v) for v in value]
    if isinstance(value, np.generic):
        return value.item()
    return value


class DecisionReplay:
    """Reuse production trackers/controllers, stopping before the threaded scheduler.

    time_ms is the controller's crossing/boundary time; requested_due_ms is its
    delay-adjusted request, NOT a scheduler execution or Android acceptance time.
    """
    def __init__(self, settings):
        self.args = runtime(settings)
        self.segment = -1
        self.reset()

    def reset(self):
        args = self.args
        self.segment += 1
        self.tap = make_tracker(args, 'tap')
        self.flick = make_tracker(args, 'flick')
        self.continuous_touch = args.output_backend == 'touch' and args.green_slides
        if self.continuous_touch:
            from auto_gbp.touch_output import TouchSlideController
            self.green = TouchSlideController(args.lane_spacing, args.green_gap_ms,
                                              args.green_tail_release_ms, args.flick_tail_guard_ms)
        elif args.green_slides:
            self.green = SlidingHoldController(args.lane_spacing, args.green_gap_ms,
                                                args.slide_overlap_ms, args.green_tail_release_ms,
                                                args.flick_tail_guard_ms)
        else:
            self.green = GreenHoldController(args.lane_spacing, args.green_gap_ms,
                                             args.green_tail_release_ms, args.flick_tail_guard_ms)
        self.green.tracker = make_tracker(args, 'green')

    def update(self, result, shape, t_ms, frame_index):
        args = self.args
        height, width = shape[:2]
        geom = frame_geometry(args, width, height)
        for tracker in (self.tap, self.flick, self.green.tracker):
            tracker.spacing, tracker.vanishing_y = geom.pitch, geom.origin
            tracker.spawn_y = geom.spawn_y
            tracker.confirmation_y = geom.confirmation_y
        now, line = t_ms / 1000, geom.observation_y * height / 900
        flicks = self.flick.update(result['flick_notes'], width, height, line, now) if args.flicks else []
        transitions, tails = [], []
        if args.green_holds:
            if not self.continuous_touch:
                flicks, tails = self.green.flick_tails(self.flick, flicks, now)
            nodes = result['green_nodes'] + [n for n in result['yellow_notes'] if n['hold_connected']]
            green_args = nodes, result['green_ribbon'], width, height, line, now
            positions = {'positions': result['green_positions']} if args.green_slides else {}
            if self.continuous_touch:
                transitions, flicks, tails = self.green.update_frame(
                    *green_args, **positions, flick_tracker=self.flick if args.flicks else None,
                    flick_events=flicks)
            else:
                transitions = self.green.update(*green_args, **positions)
        events = []

        def emit(action, token, lane, stamp, flick=False, **extra):
            delay = args.flick_delay_ms if flick and args.flick_delay_ms is not None else args.delay_ms
            events.append(dict(action=action, token=f'S{self.segment}:{token}', lane=lane,
                               time_ms=stamp * 1000, requested_due_ms=stamp * 1000 + delay,
                               observed_ms=t_ms, frame_index=frame_index,
                               segment=self.segment, **extra))

        for note_id, lane, crossed, keys in tails:
            tokens = list(keys.values())
            emit('tail-flick', tokens[0], lane, crossed, flick=True, note_id=note_id,
                 hold_tokens=[f'S{self.segment}:{t}' for t in tokens])
        for action, token, lane, crossed in transitions:
            emit(action, token, lane, crossed)
        taps = result['blue_notes'] + [n for n in result['yellow_notes'] if not n['hold_connected']]
        for note_id, lane, crossed in self.tap.update(taps, width, height, line, now):
            # Production keyboard control also relinquishes obsolete slide keys here.
            if args.green_slides:
                self.green.detach_spare_key(lane)
            emit('tap', f'T{note_id}', lane, crossed, note_id=note_id)
        for note_id, lane, crossed in flicks:
            emit('flick', f'F{note_id}', lane, crossed, flick=True, note_id=note_id)
        return events

    def stalled_taps(self, next_ms, frame_index):
        frame = self.tap.last_frame
        if frame is None or next_ms / 1000 < frame + self.tap.STALL or self.args.delay_ms < 200:
            return []
        check = frame + self.tap.STALL
        return [dict(action='tap', token=f'S{self.segment}:T{note_id}', lane=lane,
                     time_ms=stamp * 1000, requested_due_ms=stamp * 1000 + self.args.delay_ms,
                     observed_ms=check * 1000, frame_index=frame_index, segment=self.segment,
                     note_id=note_id, reason='stall')
                for note_id, lane, stamp in self.tap.stalled_taps(frame, check)]

    def snapshot(self):
        return serializable(dict(taps=self.tap.tracks, flicks=self.flick.tracks,
                                 nodes=self.green.tracker.tracks, active_holds=self.green.active))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('recording', type=Path)
    parser.add_argument('--output', required=True, type=Path, help='新建结果目录')
    parser.add_argument('--detector', default='builtin', help='builtin 或 module:function；接口见README')
    parser.add_argument('--preview', action='store_true', help='空格暂停，N单步，Q结束')
    parser.add_argument('--speed', type=finite_positive, default=1, help='仅影响预览播放速度')
    parser.add_argument('--gap-reset-ms', type=finite_positive, default=250,
                        help='超过此帧间隔重建跟踪，默认250ms')
    raw = list(argv) if argv is not None else __import__('sys').argv[1:]
    split = raw.index('--') if '--' in raw else len(raw)
    options = parser.parse_args(raw[:split])
    overrides = raw[split+1:]
    directory, metadata = recording(options.recording)
    values = settings_from(overrides=overrides, values=metadata['settings'])
    for key in ('region', 'process_width', 'crop', 'top_band', 'lower_band'):
        old, new = metadata['settings'].get(key), values.get(key)
        if isinstance(old, (list, tuple)):
            old, new = list(old), list(new)
        if key == 'top_band' and old[0] <= new[0] and new[1] <= old[1]:
            continue  # A saved top ROI contains every pixel of a narrower band.
        if old != new:
            parser.error(f'回放不能改变已录制的画面几何参数 {key}；请重新采集')
    engine = DecisionReplay(values)
    engine.args.title = metadata.get('window_title') or engine.args.title
    cv2.setNumThreads(engine.args.cv_threads)
    detector = builtin_detector
    if options.detector != 'builtin':
        module, name = options.detector.rsplit(':', 1)
        detector = getattr(importlib.import_module(module), name)
    options.output.mkdir(parents=True, exist_ok=False)
    summary = dict(schema_version=SCHEMA, complete=False, recording=str(directory),
                   recording_complete=metadata.get('complete', False), settings=values,
                   effective_settings=vars(engine.args),
                   detector=options.detector, event_time_basis='observation-line/controller boundary milliseconds',
                   scope='controller decisions only; no scheduler, jitter, touch packets or game verdicts',
                   gap_reset_ms=options.gap_reset_ms)
    dump(options.output / 'summary.json', summary)
    timings, counts, resets = [], Counter(), []
    previous = None
    count = 0
    stopped, paused = False, False
    first_ms = last_ms = None
    try:
        with (options.output / 'detections.jsonl').open('w', encoding='utf-8') as detections, \
             (options.output / 'events.jsonl').open('w', encoding='utf-8') as events:
            for row, image_path in frames(directory):
                wall_start = time.perf_counter()
                image = read_image(image_path)
                if list(image.shape) != row['shape']:
                    raise ValueError(f'帧尺寸与清单不符: {image_path}')
                stamp = row['t_ms']
                same_scene = (previous and row.get('segment', 0) == previous.get('segment', 0)
                              and row['shape'] == previous['shape'])
                pending = engine.stalled_taps(stamp, previous['index']) if same_scene else []
                if previous and (not same_scene or stamp - previous['t_ms'] > options.gap_reset_ms):
                    resets.append(dict(t_ms=stamp, frame_index=row['index'],
                                       abandoned_holds=engine.snapshot()['active_holds']))
                    engine.reset()
                    if same_scene:
                        for tracker in (engine.tap, engine.green.tracker):
                            tracker.last_frame = previous['t_ms'] / 1000
                begin = time.perf_counter()
                result, artifacts = detector(image, engine.args, options.preview)
                detected = time.perf_counter()
                produced = pending + engine.update(result, image.shape, stamp, row['index'])
                ended = time.perf_counter()
                timings.append(((detected-begin)*1000, (ended-detected)*1000))
                for event in produced:
                    counts[event['action']] += 1
                    json_line(events, event)
                json_line(detections, dict(frame_index=row['index'], t_ms=stamp, segment=engine.segment,
                                           result=serializable(result), tracks=engine.snapshot()))
                count += 1
                first_ms = stamp if first_ms is None else first_ms
                last_ms = stamp
                if options.preview:
                    canvas = artifacts.get('04_overlay.png', image).copy()
                    cv2.putText(canvas, f"frame {row['index']}  {stamp:.1f}ms  SPACE pause / N step / Q quit",
                                (10, 22), cv2.FONT_HERSHEY_SIMPLEX, .5, (255, 255, 255), 1)
                    cv2.putText(canvas, 'events: ' + ', '.join(f"{e['action']}@{e['lane']:.2f}" for e in produced),
                                (10, 44), cv2.FONT_HERSHEY_SIMPLEX, .5, (255, 255, 255), 1)
                    cv2.imshow('GBP offline replay', canvas)
                    interval = (stamp - previous['t_ms']) / 1000 if previous else 0
                    wait = max(1, round((interval/options.speed - (time.perf_counter()-wall_start))*1000))
                    key = cv2.waitKey(0 if paused else wait) & 0xff
                    while key == ord(' ') or (paused and key not in (ord('n'), ord('q'), 27)):
                        if key == ord(' '):
                            paused = not paused
                        if not paused:
                            break
                        key = cv2.waitKey(0) & 0xff
                    if key in (ord('q'), 27):
                        stopped = True
                        break
                    if key == ord('n'):
                        paused = True
                previous = row
        if count == 0:
            raise ValueError('录制中没有可回放的帧')
        summary.update(complete=not stopped, processed_frames=count, first_ms=first_ms, last_ms=last_ms,
                       event_counts=dict(counts), resets=resets, final_active_holds=engine.snapshot()['active_holds'],
                       timing_ms=dict(zip(('detector', 'controller'), [
                           dict(median=float(np.median(a)), p95=float(np.percentile(a, 95)))
                           for a in np.asarray(timings).T])))
        dump(options.output / 'summary.json', summary)
        # This is an empty human annotation form, not generated ground truth.
        dump(options.output / 'annotations.template.json', dict(
            schema_version=SCHEMA, recording=str(directory), reviewed=False,
            time_basis='time_ms', start_ms=first_ms, end_ms=last_ms,
            actions=['tap', 'hold-down', 'hold-up', 'flick', 'tail-flick'], events=[]))
    finally:
        if options.preview:
            cv2.destroyAllWindows()
    print(f'回放结果: {options.output.resolve()}；{count} 帧；{dict(counts)}')


if __name__ == '__main__':
    main()
