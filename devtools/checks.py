"""Run with python -m unittest devtools.checks; uses synthetic data, no game input."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from auto_gbp.detect_notes import analyze_top_frame, extract_markers
from auto_gbp.geometry import frame_geometry
from auto_gbp.live_preview import BandCanvas, capture_top_only
from auto_gbp.mumu_capture import MuMuCapture
from auto_gbp.tap_output import CrossingTracker, lane_projection
from .common import RecordingWriter, dump, frames, load, settings_from
from .evaluate import evaluate, match_events, main as evaluate_main
from .replay import DecisionReplay, builtin_detector, main as replay_main


def settings():
    return settings_from(values={'output_backend': 'touch', 'process_width': 1600,
                                 'touch_delay_ms': 345, 'top_band': [34, 260], 'confirmation_y': 0})


def blue_frame(y):
    image = np.zeros((900, 1600, 3), np.uint8)
    color = cv2.cvtColor(np.uint8([[[95, 230, 240]]]), cv2.COLOR_HSV2BGR)[0, 0].tolist()
    width = round(5+.36*y)
    cv2.rectangle(image, (800-width//2, y-4), (800+width//2, y+4), color, -1)
    return image


def result(nodes=(), ribbon=(), positions=()):
    return dict(blue_notes=[], yellow_notes=[], green_nodes=list(nodes), flick_notes=[],
                green_ribbon=list(ribbon) or [False]*7, green_positions=list(positions))


def node(y, role):
    return dict(center_x=800., center_y=y, green_role=role)


class MuMuChecks(unittest.TestCase):
    def setUp(self):
        import ctypes
        self.raw = np.arange(6 * 4 * 4, dtype=np.uint8).reshape(4, 6, 4)
        def transfer(handle, display, length, width, height, data):
            self.assertEqual((handle, display), (7, 2))
            width._obj.value, height._obj.value = 6, 4
            if length:
                self.assertEqual(length, self.raw.nbytes)
                ctypes.memmove(data, self.raw.ctypes.data, length)
            return 0
        self.dll = self.enterContext(patch('auto_gbp.mumu_capture.load_sdk')).return_value
        self.dll.nemu_connect.return_value = 7
        self.dll.nemu_capture_display.side_effect = transfer

    def test_one_transfer_for_disjoint_regions_and_bgr_orientation(self):
        with MuMuCapture('.', 1, 2) as sdk:
            first, second = sdk.grab_regions([dict(left=1, top=0, width=2, height=2),
                                              dict(left=0, top=3, width=4, height=1)])
            self.assertEqual(self.dll.nemu_capture_display.call_count, 2)  # size + one read
            np.testing.assert_array_equal(first, self.raw[::-1][:2, 1:3, 2::-1])
            np.testing.assert_array_equal(second, self.raw[:1, :4, 2::-1])
            np.testing.assert_array_equal(sdk.grab(sdk.region), self.raw[::-1, :, 2::-1])
        self.dll.nemu_disconnect.assert_called_once_with(7)

    def test_stale_and_recovery(self):
        with MuMuCapture('.', 1, 2) as sdk, patch('auto_gbp.mumu_capture.time.perf_counter') as now:
            now.return_value = 1.
            sdk.grab(sdk.region)
            self.assertFalse(sdk.fresh())
            self.raw[0, 0, 0] += 1
            sdk.grab(sdk.region)
            self.assertTrue(sdk.fresh())
            now.return_value = 1.4
            sdk.grab(sdk.region)
            self.assertFalse(sdk.fresh())
            self.raw[0, 0, 0] += 1
            sdk.grab(sdk.region)
            self.assertTrue(sdk.fresh())
            self.dll.nemu_capture_display.side_effect = None
            self.dll.nemu_capture_display.return_value = -1
            with self.assertRaises(RuntimeError):
                sdk.grab(sdk.region)
            self.assertFalse(sdk.fresh())

    def test_disconnect_on_failed_size_query(self):
        self.dll.nemu_capture_display.side_effect = None
        self.dll.nemu_capture_display.return_value = 1
        with self.assertRaises(RuntimeError):
            MuMuCapture('.', 1, 2)
        self.dll.nemu_disconnect.assert_called_once_with(7)

    def test_sdk_geometry_and_validation(self):
        from auto_gbp.launcher import defaults, validate
        values = defaults()
        self.assertEqual(values['capture_backend'], 'screen')
        values.update(capture_backend='mumu', output_backend='touch', send_keys=True)
        args = DecisionReplay(settings_from(values=values)).args
        self.assertEqual(frame_geometry(args, 1200, 701).extra_ref, 0)
        for field, invalid in [('mumu_instance', -1), ('mumu_display', 1)]:
            with self.assertRaises(ValueError):
                validate({**values, field: invalid})


class SparseVisionChecks(unittest.TestCase):
    def test_components_restore_offsets_and_mask(self):
        raw = np.zeros((110, 401), np.uint8)
        raw[33:40, 51:111] = 255
        raw[33:40, 233:293] = 255
        raw[3, 5] = 255
        with patch.object(cv2, 'connectedComponentsWithStats',
                          wraps=cv2.connectedComponentsWithStats) as components:
            kept, notes = extract_markers(raw, frame_shape=(900, 1600), offset=(600, 120))
            self.assertLess(components.call_args.args[0].size, raw.size // 10)
            self.assertEqual([(n['x'], n['y'], n['mask_area']) for n in notes],
                             [(651, 153, 420), (833, 153, 420)])
            raw[3, 5] = 0
            np.testing.assert_array_equal(kept, raw)
            self.assertEqual(extract_markers(raw, frame_shape=(900, 1600),
                                             offset=(600, 120), build_mask=False), (None, notes))

    def test_empty_and_noise_skip_components(self):
        raw = np.zeros((100, 601), np.uint8)
        with patch.object(cv2, 'connectedComponentsWithStats', side_effect=AssertionError):
            self.assertEqual(extract_markers(raw, build_mask=False), (None, []))
            raw[57, 291] = 255
            kept, notes = extract_markers(raw)
            self.assertEqual(notes, [])
            self.assertFalse(kept.any())

    def test_faint_ribbon_survives_face_crop_and_no_stale_pixels(self):
        for width in (800, 1200, 1600):
            # V=90 supports a hold but is below every face threshold. The 800px
            # version also exercises a four-pixel (asymmetric) opening kernel.
            image = np.zeros((900, 1600, 3), np.uint8)
            image[90:149, 783:817] = (0, 90, 0)
            image[153:164, 771:829] = (0, 220, 255)
            frame = cv2.resize(image, (width, round(width * 9 / 16)), interpolation=cv2.INTER_NEAREST)
            options = dict(green_holds=True, flicks=True, top=80, bottom=260)
            expected, preview = analyze_top_frame(frame, **options)
            self.assertTrue(expected['yellow_notes'][0]['green_above'])
            self.assertEqual(analyze_top_frame(frame, render=False, **options), (expected, {}))
            frame.fill(0)
            frame[:, width//2-5:width//2+5] = (0, 90, 0)
            result, _ = analyze_top_frame(frame, render=False, **options)
            self.assertFalse(result['yellow_notes'])
            self.assertTrue(result['green_ribbon'][3])
            frame.fill(0)
            blank, _ = analyze_top_frame(frame, render=False, **options)
            self.assertFalse(any(blank['green_ribbon']))
            self.assertTrue(result['green_ribbon'][3])
            self.assertTrue(preview['06_relevant_only.png'][:, :, 2].max() == 255)

    def test_canvas_reused_only_for_same_layout(self):
        class Capture:
            color = (12, 23, 34, 56)

            def grab(self, area):
                return np.full((area['height'], area['width'], 4), self.color, np.uint8)

        capture = Capture()
        canvas = BandCanvas()
        region = dict(left=10, top=20, width=1600, height=900)
        def grab(band, width=1200):
            return capture_top_only(capture, region, width, band, canvas=canvas)[0]

        first = grab((80, 260))
        np.testing.assert_array_equal(first[120, 600], [12, 23, 34])
        capture.color = (45, 67, 89, 0)
        second = grab((80, 260))
        self.assertIs(first, second)
        np.testing.assert_array_equal(second[120, 600], [45, 67, 89])
        shifted = grab((480, 700))
        self.assertFalse(shifted[:350].any())
        np.testing.assert_array_equal(shifted[450, 600], [45, 67, 89])
        self.assertEqual(grab((80, 260), 800).shape, (450, 800, 3))


class LaneChecks(unittest.TestCase):
    def test_mumu_1920x1080_with_toolbar(self):
        # 1200x702 capture of a 1778x1040 MuMu client (27px scaled toolbar).
        # True game y=160 maps to 27 + 160 * (675 / 900) = 147.0 px.
        engine = DecisionReplay(settings())
        shape = (702, 1200, 3)
        geom = frame_geometry(engine.args, 1200, 702)
        self.assertAlmostEqual(geom.observation_y * 702 / 900, 147.0, delta=.05)
        lane_geom = __import__('auto_gbp.geometry', fromlist=['LaneGeometry']).LaneGeometry(
            geom.observation_y, geom.pitch, geom.origin)
        events = []
        for i, y_px in enumerate([138.0, 150.0, 162.0]):
            y_ref = y_px * 900 / 702
            x_px = (800 + (5 - 3) * lane_geom.pitch(y_ref)) * 1200 / 1600
            data = result()
            data['blue_notes'] = [dict(center_x=x_px, center_y=y_px)]
            events += engine.update(data, shape, 1000 + i * 33, i)
        self.assertEqual([(e['action'], e['lane']) for e in events], [('tap', 5)])
        for i, y_px in enumerate([142.0, 152.0]):
            y_ref = y_px * 900 / 702
            nodes = [dict(center_x=(800 + (lane - 3) * lane_geom.pitch(y_ref)) * 1200 / 1600,
                          center_y=y_px, green_role='head') for lane in (0, 6)]
            events = engine.update(result(nodes), shape, 1200 + i * 17, i + 3)
        self.assertEqual(sorted(e['lane'] for e in events if e['action'] == 'hold-down'), [0, 6])
        frame = np.zeros(shape, np.uint8)
        obs_px = round(geom.observation_y * 702 / 900)
        for lane in (0, 6):
            x = round((800 + (lane - 3) * geom.pitch) * 1200 / 1600)
            frame[obs_px - 10:obs_px + 10, x - 5:x + 6] = (0, 150, 0)
        detected, _ = builtin_detector(frame, engine.args)
        self.assertEqual(detected['green_ribbon'], [True] + [False]*5 + [True])
        np.testing.assert_allclose(detected['green_positions'], [0, 6], atol=.05)

    def test_seven_independent_lanes_and_flicks(self):
        for kind in ('blue_notes', 'flick_notes'):
            engine = DecisionReplay(settings())
            geom = frame_geometry(engine.args, 1200, 701)
            lane_geom = __import__('auto_gbp.geometry', fromlist=['LaneGeometry']).LaneGeometry(
                geom.observation_y, geom.pitch, geom.origin)
            events = []
            for i, y_px in enumerate([134.0, 150.0, 166.0]):
                y_ref = y_px * 900 / 701
                pitch_px = lane_geom.pitch(y_ref) * 1200 / 1600
                data = result()
                data[kind] = [dict(center_x=600 + pitch_px * k, center_y=y_px) for k in range(-3, 4)]
                events += engine.update(data, (701, 1200, 3), 1000 + i * 33, i)
            self.assertEqual(sorted(e['lane'] for e in events), list(range(7)))

    def test_manual_geometry_and_clean_frames_are_unchanged(self):
        args = DecisionReplay(settings()).args
        # Window-size invariance: different MuMu client sizes with a 40px toolbar
        # map observation_y=160 to the same game playfield line and identical pitch.
        g_large = frame_geometry(args, 1778, 1040)
        g_small = frame_geometry(args, 1280, 760)
        self.assertAlmostEqual(g_large.pitch, 40.67, delta=.2)
        self.assertAlmostEqual(g_small.pitch, g_large.pitch, delta=.05)
        self.assertAlmostEqual(g_large.observation_y * 1040 / 900, 40 + 160 * 1000 / 900, delta=.2)
        self.assertAlmostEqual(g_small.observation_y * 760 / 900, 40 + 160 * 720 / 900, delta=.2)
        for width, height in [(1920, 1080), (1200, 675), (1600, 1000)]:
            self.assertEqual(lane_projection(args, width, height)[0], 43)
        for field, value in [('crop', (0, 0, 1200, 702)), ('title', 'Other'),
                             ('touch_size', (1920, 1200)), ('lane_spacing', 35),
                             ('observation_y', 135)]:
            args = DecisionReplay(settings()).args
            setattr(args, field, value)
            self.assertEqual(lane_projection(args, 1200, 702)[0], args.lane_spacing)

    def test_gap_requires_unique_motion_in_immediately_preceding_frame(self):
        def run(samples):
            tracker = CrossingTracker()
            return [event for t, ys in samples for event in tracker.update(
                [dict(center_x=800, center_y=y) for y in ys], 1600, 900, 160, t / 1000)]

        lead = [(0, [121]), (17, [125])]
        events = run(lead + [(184, [196]), (201, [208])])
        self.assertEqual(len(events), 1)
        self.assertAlmostEqual(events[0][2], .118, delta=.005)
        self.assertEqual(run(lead + [(230, [196])]), [])  # too late
        self.assertEqual(run(lead + [(34, []), (184, [196])]), [])  # vanished
        self.assertEqual(run(lead[1:] + [(184, [196])]), [])  # no motion
        self.assertEqual(run([(0, [124]), (17, [125]), (184, [196])]), [])  # speed mismatch
        self.assertEqual(run([(0, [121, 117]), (17, [125, 121]), (184, [196])]), [])

    def test_thin_checkpoint_cannot_start_a_new_slide(self):
        engine = DecisionReplay(settings())
        for i, y in enumerate((150, 170)):
            frame = np.zeros((900, 1600, 3), np.uint8)
            frame[60:y, 788:812] = (0, 150, 0)
            frame[y:y+3, 772:828] = (0, 230, 0)
            data, _ = builtin_detector(frame, engine.args)
            self.assertEqual([n['green_role'] for n in data['green_nodes']], ['middle'])
            self.assertEqual(engine.update(data, frame.shape, 1000 + i * 33, i), [])
        self.assertFalse(engine.green.active)


class DualLineChecks(unittest.TestCase):
    def engine(self):
        return DecisionReplay(settings_from(values={
            'output_backend': 'touch', 'touch_delay_ms': 345, 'top_band': [80, 240],
            'observation_y': 160, 'confirmation_y': 200}))

    @staticmethod
    def tap_frame(tracker, t, ys):
        return tracker.update([dict(center_x=800, center_y=y) for y in ys],
                              1600, 900, 160, t)

    def test_preview_and_trigger_keep_first_timestamp(self):
        engine = self.engine()
        for i, y in enumerate((140, 155, 165, 184, 204, 216)):
            frame = blue_frame(y)
            d, preview = builtin_detector(frame, engine.args, render=True)
            self.assertEqual(d['confirmation_line']['y'], 200)
            self.assertEqual(d['observation_line']['y'], 160)
            self.assertTrue(preview['04_overlay.png'][200, 625].any())
            events = engine.update(d, frame.shape, 1000 + i * 20, i)
            if i != 4:
                self.assertEqual(events, [])
                continue
            self.assertEqual(len(events), 1)
            self.assertAlmostEqual(events[0]['time_ms'], 1029)
            self.assertAlmostEqual(events[0]['requested_due_ms'], 1374)
            self.assertGreater(engine.tap.transit, 0)

    def test_legacy_band_and_short_delay(self):
        for values in ({'region': 'bottom'}, {'region': 'full'}, {'top_band': [34, 200]},
                       {'confirmation_y': 0}, {'delay_ms': 90}, {'flick_delay_ms': 65}):
            self.assertFalse(DecisionReplay(settings_from(values=values)).args.confirmation_y)
        from auto_gbp.launcher import validate
        for value in (-20, 150, 160, 240, 260):
            with self.assertRaises(ValueError):
                validate({'confirmation_y': value})

    def test_single_pixel_checkpoint_needs_both_sides(self):
        engine = self.engine()
        for sides in (0, 1, 2):
            frame = np.zeros((702, 1200, 3), np.uint8)
            if sides:
                frame[95:125, 592:608] = (0, 150, 0)
            if sides == 2:
                frame[126:160, 592:608] = (0, 150, 0)
            frame[125, 581:619] = (0, 225, 0)
            r, _ = builtin_detector(frame, engine.args)
            roles = [n['green_role'] for n in r['green_nodes']]
            self.assertEqual(roles, ['middle'] if sides == 2 else [])
            self.assertEqual(engine.update(r, frame.shape, 1000 + sides*17, sides), [])

    def test_multirow_interpolation_with_missing_centre_and_parallel_ribbons(self):
        engine = self.engine()
        frame = np.zeros((702, 1200, 3), np.uint8)
        from auto_gbp.geometry import LaneGeometry
        geom = frame_geometry(engine.args, 1200, 702)
        geometry = LaneGeometry(geom.observation_y, geom.pitch, geom.origin)
        conf_px = round(geom.confirmation_y * 702 / 900)
        self.assertAlmostEqual(geometry.pitch(geom.confirmation_y), 50.65, delta=.2)
        for row, delta in [(conf_px - 5, -.2), (conf_px + 5, .2)]:
            for lane in (1, 5):
                x = round((800 + (lane + delta - 3)*geometry.pitch(row/.78))*.75)
                frame[row-1:row+2, x-6:x+7] = (0, 150, 0)
        r, _ = builtin_detector(frame, engine.args)
        np.testing.assert_allclose(r['green_positions'], [1, 5], atol=.025)
        self.assertEqual(r['green_ribbon'], [False, True, False, False, False, True, False])
        frame[conf_px + 4:conf_px + 7] = 0
        self.assertEqual(builtin_detector(frame, engine.args)[0]['green_positions'], [])

    def test_stall_extrapolates_motion_only_once(self):
        engine = self.engine()
        for t, y in [(1., 128), (1.02, 135), (1.04, 142), (1.06, 150)]:
            self.assertFalse(self.tap_frame(engine.tap, t, [y]))
        self.assertFalse(engine.stalled_taps(1179, 3))
        prediction = engine.stalled_taps(1280, 3)
        self.assertEqual(len(prediction), 1)
        self.assertAlmostEqual(prediction[0]['time_ms'], 1083, delta=4)
        self.assertFalse(engine.stalled_taps(1280, 3))
        self.assertFalse(self.tap_frame(engine.tap, 1.19, [215]))

    def test_frozen_or_ambiguous_taps_are_not_predicted(self):
        for sample in ([[141], [141], [141]], [[130, 122], [138, 129], [146, 136]],
                       [[130], [137], []], [[128], [154], [132]]):
            engine = self.engine()
            for i, ys in enumerate(sample):
                self.tap_frame(engine.tap, 1.+i*.02, ys)
            self.assertEqual(engine.stalled_taps(1300, 2), [])

    def test_reacquisition_only_after_stall_and_second_line_motion(self):
        for gap, expected in [(None, 0), (.02, 0), (.32, 1), (.8, 0)]:
            tracker = self.engine().tap
            if gap:
                self.tap_frame(tracker, 1.-gap, [])
            events = []
            for i, y in enumerate((172, 182, 194, 208, 220)):
                events += self.tap_frame(tracker, 1.+i*.02, [y])
            self.assertEqual(len(events), expected)
            if expected:
                self.assertTrue(.94 < events[0][2] < 1.)
                self.assertEqual(tracker.tracks[0]['decision'], 'second-line')

    def test_ribbon_movement_uses_measured_transit(self):
        engine = self.engine()
        events = []
        for i, y in enumerate((132, 145, 155, 165, 181, 204, 215)):
            events += engine.update(result([node(y, 'head')], positions=[3]),
                                    (900, 1600, 3), 1000+i*24, i)
        self.assertEqual([e['action'] for e in events], ['hold-down', 'hold-move'])
        self.assertAlmostEqual(events[0]['time_ms'], 1060)
        self.assertAlmostEqual(events[1]['time_ms'], 1144-engine.green.tracker.transit*1000)
        self.assertGreater(events[1]['time_ms'], events[0]['time_ms'])

    def test_stalled_head_requires_far_ribbon(self):
        for supported in (False, True):
            tracker = self.engine().green.tracker
            for i, y in enumerate((128, 135, 142, 150)):
                self.assertFalse(tracker.update([node(y, 'head')], 1600, 900, 160, 1.+i*.02))
            events = tracker.update([], 1600, 900, 160, 1.27, ribbon=[False]*3+[supported]+[False]*3)
            self.assertEqual(len(events), int(supported))
            if supported:
                self.assertGreater(tracker.transit, .03)

    def test_faded_tail_requires_missing_ribbon_and_stable_role(self):
        for role, ribbon, expected in [('tail', False, 1), ('tail', True, 0), ('middle', False, 0)]:
            tracker = self.engine().green.tracker
            for i, y in enumerate((128, 135, 142, 150)):
                tracker.update([node(y, role)], 1600, 900, 160, 1.+i*.02)
            events = tracker.update([], 1600, 900, 160, 1.12, ribbon=[ribbon]*7)
            self.assertEqual(len(events), expected)
            self.assertFalse(tracker.update([], 1600, 900, 160, 1.18, ribbon=[False]*7))

    def test_stall_after_first_line_preserves_clock_for_slide(self):
        engine = self.engine()
        for i, y in enumerate((140, 148, 156, 165, 176, 188)):
            engine.update(result([node(y, 'head')]), (900, 1600, 3), 1000+i*17, i)
        start = engine.update(result(positions=[3.]), (900, 1600, 3), 1220, 6)
        self.assertEqual([e['action'] for e in start], ['hold-down'])
        move = engine.update(result(positions=[3.1]), (900, 1600, 3), 1240, 7)
        self.assertEqual([e['action'] for e in move], ['hold-move'])
        self.assertTrue(1120 < move[0]['time_ms'] < 1200)

    def test_stationary_tail_needs_unambiguous_far_line(self):
        for positions, expected in [([3.], 5), ([3.4], 7), ([3., 3.6], 7)]:
            engine = self.engine()
            for i, y in enumerate((135, 145, 156, 166, 183, 202, 221)):
                engine.update(result([node(y, 'head')], positions=[3]), (900, 1600, 3),
                              1000+i*20, i)
            ends = []
            for i, y in enumerate((113, 122, 131, 141, 152, 163, 181, 203, 220)):
                frame = result([node(y, 'tail')], positions=positions if i >= 5 else [3])
                events = engine.update(frame, (900, 1600, 3), 1220+i*20, i)
                ends.extend(i for e in events if e['action'] == 'hold-up')
            self.assertEqual(ends, [expected])

    def test_repeated_taps_share_lane_but_not_identity(self):
        engine = self.engine()
        events = []
        for i, ys in enumerate(([130], [145], [161, 105], [182, 118], [209, 135],
                                [228, 154], [171], [190], [215])):
            events += self.tap_frame(engine.tap, 1.+i*.025, ys)
        self.assertEqual([(n,l) for n,l,_ in events], [(1,3), (2,3)])

    def test_scheduler_fallback_and_cancel_without_input(self):
        from auto_gbp.tap_output import TapScheduler
        from auto_gbp.touch_output import TouchScheduler
        for cls in (TapScheduler, TouchScheduler):
            for cancel in (False, True):
                scheduler = cls(0, enabled=False)
                try:
                    engine = self.engine()
                    captured = time.perf_counter()
                    for i, y in enumerate((132, 140, 149, 159, 171)):
                        self.tap_frame(engine.tap, captured + (i-4)*.02, [y])
                    fired = threading.Event()
                    with patch.object(scheduler, 'schedule', side_effect=lambda *a: fired.set()) as send:
                        scheduler.watch_taps(engine.tap, captured, 345)
                        if cancel:
                            scheduler.cancel()
                        self.assertEqual(fired.wait(.26 if cancel else .6), not cancel)
                        if not cancel:
                            send.assert_called_once()
                            self.assertEqual(send.call_args.args[:2], (1, 3))
                            self.assertFalse(self.tap_frame(engine.tap, captured+.13, [215]))
                        self.assertIsNone(scheduler.error)
                finally:
                    scheduler.close()


class ReplayChecks(unittest.TestCase):
    def test_config_never_enables_input(self):
        values = settings_from(values={'send_keys': True, 'timing_jitter': True},
                               overrides=['--send-keys', '--timing-jitter'])
        self.assertFalse(values['send_keys'])
        self.assertFalse(values['timing_jitter'])

    def test_crossing_uses_recorded_time_once(self):
        engine = DecisionReplay(settings())
        produced = []
        for index, (y, stamp) in enumerate([(140, 1000), (155, 1010), (175, 1030), (190, 1040)]):
            image = blue_frame(y)
            detected, _ = builtin_detector(image, engine.args)
            produced += engine.update(detected, image.shape, stamp, index)
        self.assertEqual([e['action'] for e in produced], ['tap'])
        # Connected-component pixel boxes have center y+0.5 for this drawing.
        self.assertAlmostEqual(produced[0]['time_ms'], 1014.5, delta=.01)
        self.assertAlmostEqual(produced[0]['requested_due_ms'], 1359.5, delta=.01)
        self.assertEqual(produced[0]['lane'], 3)

    def test_below_line_on_start_is_ignored(self):
        engine = DecisionReplay(settings())
        for index, y in enumerate([170, 190]):
            image = blue_frame(y)
            detected, _ = builtin_detector(image, engine.args)
            self.assertEqual(engine.update(detected, image.shape, index*16, index), [])

    def test_ordinary_tail_retires_original_identity(self):
        engine = DecisionReplay(settings())
        produced = []
        # Separate heads/tails are observed twice before/at the crossing so roles confirm.
        for index, (y, role, stamp) in enumerate([
            (140, 'head', 1000), (155, 'head', 1010), (175, 'head', 1030),
            (140, 'tail', 1200), (155, 'tail', 1210), (175, 'tail', 1230),
            (140, 'head', 1400), (155, 'head', 1410), (175, 'head', 1430),
        ]):
            produced += engine.update(result([node(y, role)], [False]*3+[True]+[False]*3, [3.]),
                                      (900, 1600, 3), stamp, index)
        starts = [e for e in produced if e['action'] == 'hold-down']
        ends = [e for e in produced if e['action'] == 'hold-up']
        self.assertEqual(len(starts), 2)
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0]['token'], starts[0]['token'])
        self.assertNotEqual(starts[0]['token'], starts[1]['token'])

    def test_lossless_record_replay_is_deterministic(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base/'中文录制'
            writer = RecordingWriter(source, dict(settings=settings()), capacity=16)
            images = [blue_frame(y) for y in (140, 155, 175, 190)]
            for index, image in enumerate(images):
                self.assertTrue(writer.submit(image, 1000+index*20))
            writer.close()
            self.assertEqual(load(source/'session.json')['saved_frames'], 4)
            for (row, path), expected in zip(frames(source), images):
                actual = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
                np.testing.assert_array_equal(actual, expected)
            for name in ('first', 'second'):
                with redirect_stdout(io.StringIO()):
                    replay_main([str(source), '--output', str(base/name)])
            self.assertEqual((base/'first/events.jsonl').read_text(),
                             (base/'second/events.jsonl').read_text())
            self.assertFalse(load(base/'first/annotations.template.json')['reviewed'])
            self.assertEqual(load(base/'first/summary.json')['event_counts']['tap'], 1)
            annotations = load(base/'first/annotations.template.json')
            annotations.update(reviewed=True, events=[dict(id='tap', action='tap', lane=3, time_ms=1024.5)])
            dump(source/'annotations.json', annotations)
            with redirect_stdout(io.StringIO()):
                evaluate_main([str(base/'first'), str(source/'annotations.json'),
                               '--output', str(base/'report.json')])
            self.assertEqual(load(base/'report.json')['matched'], 1)

    def test_writer_overflow_retains_frame_number_and_time_gaps(self):
        with tempfile.TemporaryDirectory() as temporary:
            writer = RecordingWriter(Path(temporary)/'overflow', dict(settings=settings()), 1)
            entered, release = threading.Event(), threading.Event()
            encode = cv2.imencode

            def blocked_encode(*args):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test timeout')
                return encode(*args)

            with patch('devtools.common.cv2.imencode', side_effect=blocked_encode):
                try:
                    writer.submit(blue_frame(140), 10)
                    self.assertTrue(entered.wait(5))
                    self.assertTrue(writer.submit(blue_frame(150), 20))
                    self.assertFalse(writer.submit(blue_frame(160), 30))
                finally:
                    release.set()
                    writer.close()
            self.assertEqual(writer.dropped, 1)
            self.assertEqual([r['t_ms'] for r, _ in frames(writer.path)], [10, 20])
            self.assertEqual(load(writer.path/'session.json')['submitted_frames'], 3)

    def test_bottom_mode_uses_production_matching_distance(self):
        engine = DecisionReplay(settings_from(values={'region': 'bottom'}))
        distance = 55*(5+.36*600)/(5+.36*160)
        self.assertAlmostEqual(engine.tap.match_distance, distance)
        self.assertAlmostEqual(engine.green.tracker.match_distance, distance)

    def test_capture_entrypoint_with_synthetic_window(self):
        from .capture import main as capture_main
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)/'capture'
            with patch('auto_gbp.live_preview.windows_api'), \
                 patch('auto_gbp.live_preview.list_windows', return_value=[(123, 'MuMu安卓设备')]), \
                 patch('auto_gbp.live_preview.capture_region', return_value={'width': 1600, 'height': 900}), \
                 patch('auto_gbp.live_preview.capture_top_only',
                       side_effect=lambda *a: (blue_frame(140), time.perf_counter())), \
                 patch('auto_gbp.region_capture.RegionCapture'), patch('devtools.capture.mss.mss'), \
                 patch('devtools.capture.subprocess.check_output', side_effect=['testcommit', '']), \
                 redirect_stdout(io.StringIO()):
                capture_main(['--output', str(output), '--countdown', '0', '--seconds', '.03'])
            metadata = load(output/'session.json')
            self.assertTrue(metadata['complete'])
            self.assertGreater(metadata['saved_frames'], 0)
            self.assertFalse(metadata['settings']['send_keys'])

    def test_disk_error_marks_incomplete_without_deadlock(self):
        with tempfile.TemporaryDirectory() as temporary:
            writer = RecordingWriter(Path(temporary)/'broken', dict(settings=settings()), 1)
            with patch('devtools.common.cv2.imencode', side_effect=OSError('disk error')):
                writer.submit(blue_frame(140), 1.)
                with self.assertRaises(RuntimeError):
                    writer.close()
            metadata = load(writer.path/'session.json')
            self.assertFalse(metadata['complete'])
            self.assertIn('disk error', metadata['writer_error'])

    def test_segment_and_gap_reset(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            writer = RecordingWriter(base/'source', dict(settings=settings()), 8)
            for index, (y, stamp, segment) in enumerate([
                (140, 1, 0), (175, 17, 1), (140, 40, 1), (175, 400, 1),
            ]):
                writer.submit(blue_frame(y), stamp, segment)
            writer.close()
            with redirect_stdout(io.StringIO()):
                replay_main([str(writer.path), '--output', str(base/'run')])
            summary = load(base/'run/summary.json')
            self.assertEqual(len(summary['resets']), 2)
            self.assertEqual(summary['event_counts'], {})


class EvaluationChecks(unittest.TestCase):
    def annotations(self, events):
        return dict(schema_version=1, reviewed=True, time_basis='time_ms', start_ms=0, end_ms=1000,
                    actions=['tap', 'hold-down', 'hold-up', 'tail-flick'], events=events)

    def test_augmenting_matching_recovers_greedy_miss(self):
        expected = [dict(action='tap', lane=3, time_ms=t) for t in (10, 20)]
        predicted = [dict(action='tap', lane=3, time_ms=t) for t in (15, 0)]
        self.assertEqual(len(match_events(expected, predicted, 10, .1)), 2)

    def test_missing_extra_timing_and_identity_merge(self):
        labels = self.annotations([
            dict(id='h1', action='hold-down', lane=3, time_ms=100, hold_id='A'),
            dict(id='h2', action='hold-down', lane=3, time_ms=300, hold_id='B'),
            dict(id='tap', action='tap', lane=0, time_ms=500),
        ])
        predictions = [dict(action='hold-down', lane=3, time_ms=t, token='S0:TS1') for t in (105, 305)]
        predictions.append(dict(action='tap', lane=6, time_ms=500, token='S0:T2'))
        report = evaluate(labels, predictions)
        self.assertEqual((report['matched'], report['missing_count'], report['extra_count']), (2, 1, 1))
        self.assertEqual(report['identity_merges'], {'S0:TS1': ['A', 'B']})
        self.assertEqual(report['timing_ms']['median_signed'], 5)

    def test_unreviewed_form_is_not_ground_truth(self):
        labels = self.annotations([])
        labels['reviewed'] = False
        with self.assertRaises(ValueError):
            evaluate(labels, [])

    def test_reviewed_empty_interval_counts_false_positives(self):
        report = evaluate(self.annotations([]), [dict(action='tap', lane=3, time_ms=100, token='T1')])
        self.assertEqual(report['extra_count'], 1)
        self.assertIsNone(report['recall'])

    def test_keyboard_generations_are_one_identity(self):
        labels = self.annotations([
            dict(id='a', action='hold-down', lane=3, time_ms=100, hold_id='A'),
            dict(id='b', action='hold-up', lane=4, time_ms=200, hold_id='A'),
        ])
        report = evaluate(labels, [dict(action='hold-down', lane=3, time_ms=100, token='S0:S1:0'),
                                   dict(action='hold-up', lane=4, time_ms=200, token='S0:S1:1')])
        self.assertEqual(report['identity_splits'], {})


if __name__ == '__main__':
    unittest.main()
