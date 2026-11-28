"""Touchpad gesture/MT-frame regression tests: no device, network or injection."""
from contextlib import ExitStack
from pathlib import Path
import stat
import sys
import types
import unittest
from unittest.mock import MagicMock, Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'linux'))
import hybrid_touchpad as tp
import hybrid_input as bridge


class TouchpadTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.pointer = Mock()
        self.g = tp.Gestures(self.pointer, lambda: self.now)
        self.g.frame({})

    def test_single_tap_is_one_complete_left_click_after_drag_window(self):
        self.g.frame({1: (500, 400)})
        self.now = .12
        self.g.frame({})
        self.pointer.click.assert_not_called()
        self.assertAlmostEqual(self.g.next_deadline(), .12 + tp.Gestures.DRAG_TAP_WINDOW)
        self.now = .12 + tp.Gestures.DRAG_TAP_WINDOW
        self.g.flush()
        self.g.flush()
        self.pointer.click.assert_called_once_with(right=False)
        self.pointer.move.assert_not_called()

    def test_two_finger_tap_has_only_right_click_even_with_staggered_release(self):
        self.g.frame({1: (400, 400)})
        self.g.frame({1: (400, 400), 2: (520, 400)})
        self.g.frame({2: (520, 400)})
        self.now = .15
        self.g.frame({})
        self.pointer.click.assert_called_once_with(right=True)
        self.pointer.move.assert_not_called()

    def test_three_finger_tap_emits_middle_click(self):
        self.g.frame({1: (300, 400), 2: (450, 400), 3: (600, 400)})
        self.g.frame({1: (300, 400), 2: (450, 400)})
        self.g.frame({1: (300, 400)})
        self.now = .14
        self.g.frame({})
        self.pointer.click.assert_called_once_with(middle=True)
        self.pointer.move.assert_not_called()

    def test_four_finger_short_tap_never_clicks(self):
        self.g.frame({1: (200, 400), 2: (350, 400), 3: (500, 400), 4: (650, 400)})
        self.now = .1
        self.g.frame({})
        self.g.flush(1.0)
        self.pointer.click.assert_not_called()

    def test_slide_is_relative_motion_and_never_a_click(self):
        self.g.frame({1: (400, 400)})
        self.g.frame({1: (425, 420)})
        self.g.frame({1: (460, 410)})
        self.g.frame({})
        self.g.flush(1.0)
        # Same timestamp uses MIN_GAIN = 0.45: (25*0.45=11.25->11, 20*0.45=9.0->9),
        # next (35*0.45+0.25=16.0->16, -10*0.45+0.0=-4.5->-4).
        self.assertEqual([c.args for c in self.pointer.move.call_args_list], [(11, 9), (16, -4)])
        self.pointer.click.assert_not_called()

    def test_pointer_acceleration_three_zone_maps_slow_normal_and_fast_swipes(self):
        # Slow micro-aiming: 20px in 0.2s (~6.35 mm/s) stays in precision decel zone (< 0.80).
        self.g.frame({1: (200, 400)}, timestamp=0.0)
        self.g.frame({1: (220, 400)}, timestamp=0.2)
        slow_dx = self.pointer.move.call_args.args[0]
        self.assertEqual(slow_dx, 12)
        self.pointer.move.reset_mock()
        # Natural 1:1 physical glide: 6px per 15ms (~25.4 mm/s) stays near 0.80-0.95 gain.
        t, x = 0.50, 220
        self.g.frame({1: (x, 400)}, timestamp=t)
        norm_moves = []
        for _ in range(5):
            t += 0.015
            x += 6
            self.g.frame({1: (x, 400)}, timestamp=t)
            if self.pointer.move.called:
                norm_moves.append(self.pointer.move.call_args.args[0])
                self.pointer.move.reset_mock()
        self.assertGreaterEqual(norm_moves[-1], 4)
        self.assertLessEqual(norm_moves[-1], 7)
        # Fast flick: 120px in 0.05s (~152 mm/s) ramps cleanly into ballistic cap (1.85).
        self.g.frame({1: (x + 120, 400)}, timestamp=t + 0.05)
        fast_dx = self.pointer.move.call_args.args[0]
        self.assertGreaterEqual(fast_dx, 195)
        self.assertLessEqual(fast_dx, int(120 * tp.Gestures.MAX_GAIN) + 1)

    def test_velocity_tracker_smooths_jitter_keeps_diagonals_and_resets_on_reversal(self):
        # Alternating dt jitter (8ms / 16ms) at steady ~63 mm/s yields smooth consistent gain.
        self.g.frame({1: (200, 400)}, timestamp=0.0)
        x, t = 200, 0.0
        gains = []
        for step, dt in enumerate((0.008, 0.016, 0.008, 0.016, 0.008, 0.016)):
            t += dt
            x += 12
            self.g.frame({1: (x, 400)}, timestamp=t)
            if step >= 2:
                gains.append(tp.Gestures._gain_for_speed_mm_s(self.g.smooth_speed))
        self.assertLess(max(gains) - min(gains), 0.15)
        # Immediate direction reversal into slow micro-aiming drops gain back into decel zone.
        self.pointer.move.reset_mock()
        self.g.frame({1: (x - 4, 400)}, timestamp=t + 0.030)
        self.assertLess(self.g.smooth_speed, 12.0)
        self.assertLess(tp.Gestures._gain_for_speed_mm_s(self.g.smooth_speed), tp.Gestures.BASE_GAIN)
        # Integer-grid diagonal stairsteps must NOT wipe the rolling velocity window.
        self.g.frame({}, timestamp=t + 0.20)
        dx_seq = [(4, 0), (0, 4), (4, 0), (0, 4)]
        cx, cy, t = 300, 300, t + 0.30
        self.g.frame({2: (cx, cy)}, timestamp=t)
        for sdx, sdy in dx_seq:
            t += 0.012
            cx += sdx
            cy += sdy
            self.g.frame({2: (cx, cy)}, timestamp=t)
        self.assertEqual(len(self.g.motion_history), 4)

    def test_small_motion_accumulates_and_cancel_discards_fraction(self):
        self.g.frame({1: (400, 400)})
        self.g.frame({1: (425, 400)})
        self.pointer.move.reset_mock()
        self.g.fraction = (0.0, 0.0)
        for x in range(426, 435):
            self.g.frame({1: (x, 400)})
        # 9 steps * 0.45 = 4.05 -> total moved 4, remainder 0.05.
        self.assertEqual(sum(c.args[0] for c in self.pointer.move.call_args_list), 4)
        self.assertAlmostEqual(self.g.fraction[0], 0.05)
        self.g.cancel()
        self.assertEqual(self.g.fraction, (0.0, 0.0))
        self.g.frame({})
        self.g.frame({2: (500, 400)})
        self.g.frame({2: (480, 400)})
        self.assertEqual(self.pointer.move.call_args.args, (-9, 0))

    def test_tap_and_drag_holds_left_button_and_releases_on_lift_or_cancel(self):
        # First tap lifts at t=0.08 -> arms pending tap until t=0.30.
        self.g.frame({1: (400, 400)}, timestamp=0.0)
        self.g.frame({}, timestamp=0.08)
        self.pointer.click.assert_not_called()
        # Second touch within DRAG_TAP_WINDOW -> slide engages BTN_LEFT drag.
        self.g.frame({2: (400, 400)}, timestamp=0.15)
        self.g.frame({2: (430, 400)}, timestamp=0.20)
        self.pointer.set_button.assert_called_once_with(bridge.BTN_LEFT, True)
        self.pointer.move.assert_called()
        self.pointer.click.assert_not_called()
        # Lifting releases BTN_LEFT without emitting an extra click.
        self.g.frame({}, timestamp=0.40)
        self.assertEqual([c.args for c in self.pointer.set_button.call_args_list],
                         [(bridge.BTN_LEFT, True), (bridge.BTN_LEFT, False)])
        self.g.flush(1.0)
        self.pointer.click.assert_not_called()

    def test_cancel_while_dragging_releases_left_button(self):
        self.g.frame({1: (400, 400)}, timestamp=0.0)
        self.g.frame({}, timestamp=0.08)
        self.g.frame({2: (400, 400)}, timestamp=0.15)
        self.g.frame({2: (430, 400)}, timestamp=0.20)
        self.g.cancel()
        self.assertEqual([c.args for c in self.pointer.set_button.call_args_list],
                         [(bridge.BTN_LEFT, True), (bridge.BTN_LEFT, False)])
        self.assertFalse(self.g.dragging)

    def test_double_tap_emits_two_left_clicks_immediately(self):
        self.g.frame({1: (400, 400)}, timestamp=0.0)
        self.g.frame({}, timestamp=0.06)
        self.g.frame({2: (402, 400)}, timestamp=0.14)
        self.g.frame({}, timestamp=0.20)
        self.assertEqual([call.kwargs for call in self.pointer.click.call_args_list],
                         [{'right': False}, {'right': False}])
        self.pointer.set_button.assert_not_called()

    def test_two_finger_vertical_and_horizontal_scroll_with_no_cursor_jump(self):
        # Vertical two-finger slide -> natural vertical scroll, slight X jitter suppressed.
        self.g.frame({1: (400, 400), 2: (520, 400)}, timestamp=0.0)
        self.g.frame({1: (402, 430), 2: (522, 430)}, timestamp=0.04)
        self.pointer.scroll.assert_called_once_with(v120=90, h120=0)
        self.pointer.move.assert_not_called()
        # Staggered lift of one finger must NOT jump cursor.
        self.g.frame({2: (522, 460)}, timestamp=0.08)
        self.pointer.move.assert_not_called()
        self.g.frame({}, timestamp=0.12)
        self.g.flush(1.0)
        self.pointer.click.assert_not_called()
        # Horizontal two-finger slide -> natural horizontal scroll.
        self.pointer.scroll.reset_mock()
        self.g.frame({3: (400, 400), 4: (400, 500)}, timestamp=1.5)
        self.g.frame({3: (360, 402), 4: (360, 502)}, timestamp=1.55)
        self.pointer.scroll.assert_called_once_with(v120=0, h120=120)

    def test_edge_palm_brush_is_ignored_while_interior_finger_moves(self):
        self.g.frame({1: (500, 400)}, timestamp=0.0)
        self.g.frame({1: (530, 400)}, timestamp=0.05)
        self.pointer.move.reset_mock()
        # Palm brushes left bezel (x=8 < EDGE_MARGIN=24): interior finger keeps moving!
        self.g.frame({1: (555, 400), 2: (8, 400)}, timestamp=0.10)
        self.pointer.move.assert_called()
        self.pointer.scroll.assert_not_called()
        # Palm lifts off bezel -> interior finger continues cleanly without reset.
        self.pointer.move.reset_mock()
        self.g.frame({1: (580, 400)}, timestamp=0.15, released={2: (8, 400)})
        self.pointer.move.assert_called()

    def test_brief_second_finger_brush_does_not_permanently_lock_cursor(self):
        self.g.frame({1: (400, 400)}, timestamp=0.0)
        self.g.frame({1: (430, 400)}, timestamp=0.05)
        self.pointer.move.reset_mock()
        # Accidental interior second finger appears and leaves without scrolling.
        self.g.frame({1: (430, 400), 2: (600, 400)}, timestamp=0.08)
        self.g.frame({1: (430, 400)}, timestamp=0.10)
        self.g.frame({1: (460, 400)}, timestamp=0.15)
        self.pointer.move.assert_called()
        self.pointer.click.assert_not_called()

    def test_multi_finger_motion_long_press_and_four_fingers_do_not_click(self):
        for points in ({1: (400, 400)}, {1: (400, 400), 2: (500, 400)},
                       {1: (200, 200), 2: (300, 200), 3: (400, 200), 4: (500, 200)}):
            self.g.frame(points)
            self.now += 1
            self.g.frame({})
            self.now += 1
            self.g.flush()
        self.pointer.click.assert_not_called()
        self.pointer.move.assert_not_called()

    def test_cancel_and_held_contact_on_entry_require_all_up(self):
        self.g.cancel()
        self.g.frame({1: (400, 400)})
        self.g.frame({1: (500, 400)})
        self.g.frame({})
        self.g.flush(1.0)
        self.pointer.move.assert_not_called()
        self.pointer.click.assert_not_called()
        self.g.frame({2: (400, 400)}, timestamp=1.2)
        self.g.frame({}, timestamp=1.25)
        self.g.flush(1.6)
        self.pointer.click.assert_called_once_with(right=False)

    def test_binary_frames_split_across_reads_and_no_partial_frame_gesture(self):
        reader = tp.Touchpad(self.pointer, lambda: self.now)
        reader.fd = 42
        reader.gestures.frame({})
        records = [(3, 47, 0), (3, 57, 17), (3, 53, 400), (3, 54, 400), (0, 0, 0),
                   (3, 47, 1), (3, 57, 18), (3, 53, 520), (3, 54, 400), (0, 0, 0),
                   (3, 47, 0), (3, 57, -1), (0, 0, 0), (3, 47, 1), (3, 57, -1), (0, 0, 0)]
        data = b''.join(tp.EVENT.pack(0, 0, *e) for e in records)
        chunks = [data[:11], data[11:47], data[47:], BlockingIOError()]
        with patch.object(tp.os, 'read', side_effect=chunks):
            reader.poll()
        self.pointer.click.assert_called_once_with(right=True)
        self.assertEqual(reader.buffer, b'')

    def test_repeated_tap_at_identical_position_retains_kernel_slot_coordinates(self):
        reader = tp.Touchpad(self.pointer, lambda: self.now)
        reader.gestures.frame({})
        for event in [(3, 47, 0), (3, 57, 17), (3, 53, 400), (3, 54, 400), (0, 0, 0),
                      (3, 57, -1), (0, 0, 0), (3, 57, 18), (0, 0, 0), (3, 57, -1), (0, 0, 0)]:
            reader._event(*event, True)
        self.assertEqual(self.pointer.click.call_count, 2)
        self.assertEqual(reader.slots[0], {'id': -1, 'x': 400, 'y': 400})
        self.pointer.move.assert_not_called()

    def test_held_initial_slot_blocks_until_every_contact_releases(self):
        reader = tp.Touchpad(self.pointer, lambda: self.now)
        reader.slot = 3
        reader.slots = {3: {'id': 12, 'x': 400, 'y': 420}}
        for event in [(3, 47, 0), (3, 57, 17), (3, 53, 420), (3, 54, 400), (0, 0, 0),
                      (3, 57, -1), (0, 0, 0), (3, 47, 3), (3, 57, -1), (0, 0, 0)]:
            reader._event(*event, True)
        reader.gestures.flush(1.0)
        self.pointer.click.assert_not_called()
        for event in [(3, 57, 18), (0, 0, 0), (3, 57, -1), (0, 0, 0)]:
            reader._event(*event, True, timestamp=1.2)
        reader.gestures.flush(1.6)
        self.pointer.click.assert_called_once_with(right=False)

    def test_disabled_reader_discards_gesture_and_overflow_recovers_gracefully(self):
        reader = tp.Touchpad(self.pointer, lambda: self.now)
        for event in [(3, 47, 0), (3, 57, 17), (3, 53, 400), (3, 54, 400), (0, 0, 0), (3, 57, -1), (0, 0, 0)]:
            reader._event(*event, False)
        self.pointer.click.assert_not_called()
        # SYN_DROPPED resyncs safely instead of raising OSError and killing desktop.
        reader._event(0, 3, 0, True)
        reader._event(0, 0, 0, True)
        self.assertFalse(reader.dropped)
        self.assertTrue(reader.gestures.blocked)
        self.pointer.click.assert_not_called()

    def test_invalid_slot_and_coordinate_fail_closed(self):
        reader = tp.Touchpad(self.pointer)
        with self.assertRaises(OSError):
            reader._event(3, 47, 99, True)
        reader._event(3, 57, 1, True)
        with self.assertRaises(OSError):
            reader._event(3, 53, 99999, True)

    def reader(self, pointer=None):
        reader = tp.Touchpad(self.pointer if pointer is None else pointer, lambda: self.now)
        reader.gestures.frame({})
        return reader

    def events(self, reader, records, enabled=True):
        for event in records:
            reader._event(*event, enabled)

    def test_two_finger_tap_all_press_and_release_orders(self):
        for first in (None, 1, 2):
            for last in (None, 1, 2):
                with self.subTest(first=first, last=last):
                    self.setUp()
                    points = {1: (400, 400), 2: (520, 400)}
                    if first is not None:
                        self.g.frame({first: points[first]})
                        self.now = .04
                    self.g.frame(points)
                    if last is not None:
                        self.now = .1
                        self.g.frame({last: points[last]})
                        self.pointer.click.assert_not_called()
                    self.now = .16
                    self.g.frame({})
                    self.g.frame({})
                    self.pointer.click.assert_called_once_with(right=True)
                    self.pointer.move.assert_not_called()

    def test_two_finger_tap_accepts_jitter_through_exact_slop(self):
        self.g.frame({1: (400, 400), 2: (520, 400)})
        self.g.frame({1: (418, 400), 2: (502, 400)})  # Exactly SLOP=18 units each.
        self.now = .12
        self.g.frame({})
        self.pointer.click.assert_called_once_with(right=True)
        self.pointer.move.assert_not_called()

    def test_either_finger_movement_and_return_cannot_become_right_click(self):
        for moving in (1, 2):
            with self.subTest(moving=moving):
                self.setUp()
                points = {1: (400, 400), 2: (520, 400)}
                self.g.frame(points)
                self.g.frame({**points, moving: (points[moving][0] + 19, 400)})
                self.g.frame(points)
                self.g.frame({moving: points[moving]})
                self.g.frame({})
                self.pointer.click.assert_not_called()
                self.pointer.move.assert_not_called()

    def test_timeout_uses_first_down_and_last_up_inclusive_boundary(self):
        for count in (1, 2):
            for duration in (.35, .350001, 1):
                with self.subTest(count=count, duration=duration):
                    self.setUp()
                    points = {n: (300 + n * 100, 400) for n in range(1, count + 1)}
                    self.g.frame(points)
                    if count == 2:
                        self.now = .1
                        self.g.frame({2: points[2]})
                        self.pointer.click.assert_not_called()
                    self.now = duration
                    self.g.frame({})
                    self.now = duration + tp.Gestures.DRAG_TAP_WINDOW + 0.01
                    self.g.flush()
                    if duration <= .35:
                        self.pointer.click.assert_called_once_with(right=count == 2)
                    else:
                        self.pointer.click.assert_not_called()

    def test_late_second_finger_cannot_restart_tap_deadline(self):
        self.g.frame({1: (400, 400)})
        self.now = .36
        self.g.frame({1: (400, 400), 2: (520, 400)})
        self.now = .4
        self.g.frame({})
        self.pointer.click.assert_not_called()

    def test_tracking_id_replacement_without_all_up_is_not_a_left_tap(self):
        self.g.frame({1: (400, 400)})
        self.g.frame({2: (400, 400)})
        self.g.frame({})
        self.g.flush(1.0)
        self.pointer.click.assert_not_called()

    def test_new_contact_after_first_lift_cancels_right_tap(self):
        for replacement in (2, 3):
            with self.subTest(replacement=replacement):
                self.setUp()
                self.g.frame({1: (400, 400), 2: (520, 400)})
                self.g.frame({1: (400, 400)})
                self.g.frame({1: (400, 400), replacement: (520, 400)})
                self.g.frame({})
                self.pointer.click.assert_not_called()

    def test_simultaneous_lift_and_new_contact_cancels_right_tap(self):
        self.g.frame({1: (400, 400), 2: (520, 400)})
        self.g.frame({1: (400, 400), 3: (520, 400)})
        self.g.frame({})
        self.pointer.click.assert_not_called()

    def test_slide_then_second_finger_cannot_become_right_tap(self):
        self.g.frame({1: (400, 400)})
        self.g.frame({1: (425, 400)})
        self.g.frame({1: (425, 400), 2: (520, 400)})
        self.g.frame({})
        self.g.flush(1.0)
        self.pointer.move.assert_called_once_with(11, 0)
        self.pointer.click.assert_not_called()

    def test_two_separate_single_taps_beyond_drag_window_remain_two_left_clicks(self):
        for ident in (1, 2):
            self.g.frame({ident: (400, 400)})
            self.now += .05
            self.g.frame({})
            self.now += tp.Gestures.DRAG_TAP_WINDOW + 0.05
            self.g.flush()
        self.assertEqual([call.kwargs for call in self.pointer.click.call_args_list],
                         [{'right': False}, {'right': False}])

    def test_cancel_two_finger_tap_during_release_requires_all_up(self):
        self.g.frame({1: (400, 400), 2: (520, 400)})
        self.g.frame({1: (400, 400)})
        self.g.cancel()
        self.g.frame({1: (400, 400)})
        self.g.frame({})
        self.pointer.click.assert_not_called()
        self.g.frame({3: (400, 400), 4: (520, 400)})
        self.g.frame({})
        self.pointer.click.assert_called_once_with(right=True)

    def test_backwards_timestamp_cancels_instead_of_clicking(self):
        self.now = .2
        self.g.frame({1: (400, 400), 2: (520, 400)})
        self.now = .1
        self.g.frame({})
        self.pointer.click.assert_not_called()

    def test_poll_uses_event_time_not_batch_processing_time(self):
        for duration_us, expected in ((150000, True), (400000, False)):
            with self.subTest(duration_us=duration_us):
                self.setUp()
                reader = self.reader()
                reader.fd = 42
                down = [(3, 47, 0), (3, 57, 17), (3, 53, 400), (3, 54, 400),
                        (3, 47, 1), (3, 57, 18), (3, 53, 520), (3, 54, 400), (0, 0, 0)]
                up = [(3, 47, 0), (3, 57, -1), (3, 47, 1), (3, 57, -1), (0, 0, 0)]
                data = (b''.join(tp.EVENT.pack(10, 0, *e) for e in down) +
                        b''.join(tp.EVENT.pack(10, duration_us, *e) for e in up))
                with patch.object(tp.os, 'read', side_effect=[data, BlockingIOError()]):
                    reader.poll()
                if expected:
                    self.pointer.click.assert_called_once_with(right=True)
                else:
                    self.pointer.click.assert_not_called()

    def test_short_tap_is_not_lost_when_poll_processing_is_delayed(self):
        reader = self.reader()
        reader.fd = 42
        down = [(3, 47, 0), (3, 57, 17), (3, 53, 400), (3, 54, 400),
                (3, 47, 1), (3, 57, 18), (3, 53, 520), (3, 54, 400), (0, 0, 0)]
        up = [(3, 47, 0), (3, 57, -1), (3, 47, 1), (3, 57, -1), (0, 0, 0)]
        for now, micros, records in ((1, 0, down), (3, 150000, up)):
            self.now = now
            data = b''.join(tp.EVENT.pack(10, micros, *e) for e in records)
            with patch.object(tp.os, 'read', side_effect=[data, BlockingIOError()]):
                reader.poll()
        self.pointer.click.assert_called_once_with(right=True)

    def test_event_time_deadline_boundary_at_nonzero_clock(self):
        for start_us in (100000, 10000000, 1234567890123):
            for elapsed_us, expected in ((350000, True), (350001, False)):
                with self.subTest(start_us=start_us, elapsed_us=elapsed_us):
                    self.setUp()
                    self.g.frame({1: (400, 400), 2: (520, 400)},
                                 timestamp=start_us / 1_000_000)
                    self.g.frame({}, timestamp=(start_us + elapsed_us) / 1_000_000)
                    self.assertEqual(self.pointer.click.call_count, int(expected))

    def test_release_frame_motion_cancels_tap(self):
        for count in (1, 2):
            with self.subTest(count=count):
                self.setUp()
                reader = self.reader()
                for slot in range(count):
                    self.events(reader, [(3, 47, slot), (3, 57, slot + 1),
                                         (3, 53, 400 + slot * 100), (3, 54, 400)])
                self.events(reader, [(0, 0, 0), (3, 47, 0), (3, 53, 450), (3, 57, -1)])
                for slot in range(1, count):
                    self.events(reader, [(3, 47, slot), (3, 57, -1)])
                self.events(reader, [(0, 0, 0)])
                reader.gestures.flush(1.0)
                self.pointer.click.assert_not_called()
                self.pointer.move.assert_not_called()

    def test_unreported_second_contact_in_release_frame_cannot_be_left_click(self):
        reader = self.reader()
        self.events(reader, [(3, 47, 0), (3, 57, 1), (3, 53, 400), (3, 54, 400), (0, 0, 0),
                             (3, 47, 1), (3, 57, 2), (3, 53, 520), (3, 54, 400), (3, 57, -1),
                             (3, 47, 0), (3, 57, -1), (0, 0, 0)])
        reader.gestures.flush(1.0)
        self.pointer.click.assert_not_called()

    def test_duplicate_tracking_ids_are_not_collapsed_into_single_tap(self):
        reader = self.reader()
        self.events(reader, [(3, 47, 0), (3, 57, 1), (3, 53, 400), (3, 54, 400),
                             (3, 47, 1), (3, 57, 1), (3, 53, 520), (3, 54, 400), (0, 0, 0),
                             (3, 47, 0), (3, 57, -1), (3, 47, 1), (3, 57, -1), (0, 0, 0)])
        reader.gestures.flush(1.0)
        self.pointer.click.assert_not_called()

    def test_repeated_two_finger_taps_reuse_slot_coordinates(self):
        reader = self.reader()
        for pair in ((17, 18), (19, 20)):
            for slot, ident in enumerate(pair):
                self.events(reader, [(3, 47, slot), (3, 57, ident)])
                if pair == (17, 18):
                    self.events(reader, [(3, 53, 400 + slot * 100), (3, 54, 400)])
            self.events(reader, [(0, 0, 0), (3, 47, 0), (3, 57, -1), (0, 0, 0),
                                 (3, 47, 1), (3, 57, -1), (0, 0, 0)])
        self.assertEqual([call.kwargs for call in self.pointer.click.call_args_list],
                         [{'right': True}, {'right': True}])
        self.pointer.move.assert_not_called()

    def test_resume_in_middle_of_two_finger_tap_does_not_click(self):
        reader = self.reader()
        self.events(reader, [(3, 47, 0), (3, 57, 1), (3, 53, 400), (3, 54, 400),
                             (3, 47, 1), (3, 57, 2), (3, 53, 520), (3, 54, 400), (0, 0, 0)])
        reader.cancel()
        self.events(reader, [(3, 47, 0), (3, 57, -1), (0, 0, 0)], enabled=False)
        self.events(reader, [(3, 47, 1), (3, 57, -1), (0, 0, 0)])
        self.pointer.click.assert_not_called()

    def test_overflow_after_two_finger_down_recovers_without_clicking(self):
        reader = self.reader()
        self.events(reader, [(3, 47, 0), (3, 57, 1), (3, 53, 400), (3, 54, 400),
                             (3, 47, 1), (3, 57, 2), (3, 53, 520), (3, 54, 400), (0, 0, 0),
                             (0, 3, 0), (3, 47, 0), (3, 57, -1), (3, 47, 1), (3, 57, -1),
                             (0, 0, 0)])
        self.pointer.click.assert_not_called()
        self.assertEqual(reader.released, {})
        self.assertFalse(reader.dropped)
        self.assertTrue(reader.gestures.blocked)

    def test_slot_changes_without_report_never_emit_partial_left_click(self):
        reader = self.reader()
        self.events(reader, [(3, 47, 0), (3, 57, 1), (3, 53, 400), (3, 54, 400), (0, 0, 0),
                             (3, 47, 1), (3, 57, 2), (3, 53, 520), (3, 54, 400)])
        self.pointer.click.assert_not_called()
        self.events(reader, [(0, 0, 0), (3, 47, 1), (3, 57, -1)])
        self.pointer.click.assert_not_called()
        self.events(reader, [(0, 0, 0), (3, 47, 0), (3, 57, -1)])
        self.pointer.click.assert_not_called()
        self.events(reader, [(0, 0, 0)])
        self.pointer.click.assert_called_once_with(right=True)

    def test_real_uinput_bridge_emits_only_one_complete_right_click(self):
        mouse = bridge.UInputKeyboard()
        mouse.fd = 23
        reader = self.reader(mouse)
        with patch.object(bridge.os, 'write', side_effect=lambda fd, packet: len(packet)) as write:
            self.events(reader, [(3, 47, 0), (3, 57, 17), (3, 53, 400), (3, 54, 400), (0, 0, 0),
                                 (3, 47, 1), (3, 57, 18), (3, 53, 520), (3, 54, 400), (0, 0, 0),
                                 (3, 47, 0), (3, 57, -1), (0, 0, 0),
                                 (3, 47, 1), (3, 57, -1), (0, 0, 0), (0, 0, 0)])
        write.assert_called_once()
        self.assertEqual(write.call_args.args[0], 23)
        packet = write.call_args.args[1]
        events = [bridge.EVENT.unpack_from(packet, at)[2:]
                  for at in range(0, len(packet), bridge.EVENT.size)]
        self.assertEqual(events, [(bridge.EV_KEY, bridge.BTN_RIGHT, 1), (0, 0, 0),
                                  (bridge.EV_KEY, bridge.BTN_RIGHT, 0), (0, 0, 0)])

    def test_close_releases_only_owned_descriptor(self):
        reader = tp.Touchpad(self.pointer)
        reader.fd = 42
        with patch.object(tp.os, 'close') as close:
            reader.close()
            reader.close()
        close.assert_called_once_with(42)
        self.assertIsNone(reader.fd)


class TouchpadOpenTests(unittest.TestCase):
    def open_reader(self, *, held=False, clock_error=False):
        """Mock sysfs/evdev so open() can be checked on Windows without devices."""
        stack = ExitStack()
        self.addCleanup(stack.close)
        node = MagicMock()
        node.name = 'event4'
        node.__truediv__.return_value.read_text.return_value = '13:68'
        base, input_root = MagicMock(), MagicMock()
        base.__truediv__.return_value.glob.return_value = [node]
        input_root.__truediv__.return_value.resolve.return_value = node
        fs = Mock()
        fs._device_path.return_value = '/sys/devices/goodix'

        def ioctl(fd, request, values, *args):
            if request == tp.EVIOCSCLOCKID and clock_error:
                raise OSError('monotonic event clock unavailable')
            if request == 0x80184540 + tp.ABS_MT_SLOT:
                values[:3] = type(values)('i', [1, 0, 1])
            elif request & 0xffff == 0x450a:
                data = ([-1, 7 if held else -1] if values[0] == tp.ABS_MT_TRACKING_ID
                        else [400, 500])
                values[1:] = type(values)('i', data)

        fake = types.SimpleNamespace(ioctl=Mock(side_effect=ioctl))
        patches = [patch.dict(sys.modules, {'fcntl': fake}),
                   patch.object(tp, 'HardwareFS', return_value=fs),
                   patch.object(tp, 'resolve_touch_device', return_value='1-005d'),
                   patch.object(tp, 'Path', side_effect=[base, input_root]),
                   patch.object(tp.time, 'CLOCK_MONOTONIC', 1, create=True),
                   patch.object(tp.os, 'O_NONBLOCK', 0x800, create=True),
                   patch.object(tp.os, 'O_CLOEXEC', 0x80000, create=True),
                   patch.object(tp.os, 'O_NOFOLLOW', 0x20000, create=True),
                   patch.object(tp.os, 'open', return_value=42),
                   patch.object(tp.os, 'fstat', return_value=types.SimpleNamespace(
                       st_mode=stat.S_IFCHR, st_rdev=0)),
                   patch.object(tp.os, 'major', return_value=13, create=True),
                   patch.object(tp.os, 'minor', return_value=68, create=True)]
        for item in patches:
            stack.enter_context(item)
        closed = stack.enter_context(patch.object(tp.os, 'close'))
        reader = tp.Touchpad(Mock())
        if clock_error:
            with self.assertRaisesRegex(OSError, 'monotonic'):
                reader.open()
        else:
            reader.open()
        return reader, fake.ioctl, closed

    def test_open_sets_monotonic_event_clock_and_initial_idle_snapshot(self):
        reader, ioctl, _ = self.open_reader()
        request = next(c for c in ioctl.call_args_list if c.args[1] == tp.EVIOCSCLOCKID)
        self.assertEqual(list(request.args[2]), [1])
        self.assertEqual(reader.slot, 1)
        self.assertFalse(reader.gestures.blocked)
        self.assertEqual(reader.slots[1], {'id': -1, 'x': 500, 'y': 500})

    def test_open_with_held_contact_requires_an_all_up_report(self):
        reader, _, _ = self.open_reader(held=True)
        self.assertTrue(reader.gestures.blocked)
        reader._event(3, 57, -1, True)
        reader._event(0, 0, 0, True)
        self.assertFalse(reader.gestures.blocked)
        reader.gestures.pointer.click.assert_not_called()

    def test_syn_dropped_resyncs_live_kernel_slots_without_raising(self):
        reader, ioctl, _ = self.open_reader(held=False)
        ioctl.reset_mock()
        reader._event(0, 3, 0, True)
        self.assertTrue(reader.dropped)
        reader._event(0, 0, 0, True)
        self.assertFalse(reader.dropped)
        self.assertFalse(reader.gestures.blocked)
        self.assertTrue(any(c.args[1] == 0x80184540 + tp.ABS_MT_SLOT for c in ioctl.call_args_list))

    def test_event_clock_setup_failure_closes_and_does_not_publish_reader(self):
        reader, _, closed = self.open_reader(clock_error=True)
        closed.assert_called_once_with(42)
        self.assertIsNone(reader.fd)


if __name__ == '__main__':
    unittest.main()
