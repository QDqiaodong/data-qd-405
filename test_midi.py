from fractions import Fraction
from io import BytesIO
import struct
import tracemalloc
import unittest

from midi import (ClipResult, FrameInfo, MidiError, SalvageResult,
                  extract_clip, read_timeline, salvage_stream)
from sample import END, file, fixture


class ReadOnly:
    """Source that only exposes ``read(n)``."""

    def __init__(self, data):
        self.data = data
        self.position = 0

    def read(self, size):
        chunk = self.data[self.position:self.position + size]
        self.position += len(chunk)
        return chunk


def vlq(value):
    out = bytearray([value & 127])
    value >>= 7
    while value:
        out.append((value & 127) | 128)
        value >>= 7
    out.reverse()
    return bytes(out)


def meta(kind, payload):
    return b'\xff' + bytes([kind]) + vlq(len(payload)) + payload


class MidiTests(unittest.TestCase):
    def test_tempo_switch_and_running_status(self):
        got = list(read_timeline(BytesIO(fixture())))
        self.assertEqual([(row.tick, row.microseconds, row.status) for row in got],
                         [(0, 0, 144), (480, 500000, 144), (960, 1500000, 145)])
        self.assertEqual(got[1].data, bytes([60, 0]))

    def test_exact_fraction_and_track_tie_order(self):
        data = file(bytes.fromhex('01900100') + END, bytes.fromhex('01900200') + END, division=3)
        got = list(read_timeline(BytesIO(data)))
        self.assertEqual([event.track for event in got], [0, 1])
        self.assertEqual(got[1].microseconds, Fraction(500000, 3))

    def test_overlong_vlq_and_running_status_after_meta(self):
        for track in (bytes.fromhex('8181818100'), bytes.fromhex('00900100 00ff0100 000100')):
            with self.assertRaises(MidiError):
                list(read_timeline(BytesIO(file(track + END))))


class ClipTests(unittest.TestCase):
    def test_window_events_and_relative_readback(self):
        result = extract_clip(ReadOnly(fixture()), 480, 960)
        self.assertIsInstance(result, ClipResult)
        self.assertEqual(result.dropped_tracks, ())
        self.assertEqual(result.start_microseconds, 500000)
        self.assertEqual([(event.track, event.tick, event.status, event.data)
                          for event in result.events],
                         [(1, 480, 144, bytes([60, 0]))])
        back = list(read_timeline(BytesIO(result.midi_bytes)))
        self.assertEqual([(event.track, event.tick, event.status, event.data)
                          for event in back],
                         [(1, 0, 144, bytes([60, 0]))])

    def test_tempo_reexpressed_relative_to_clip(self):
        conductor = (vlq(100) + meta(81, (250000).to_bytes(3, 'big'))
                     + vlq(100) + meta(81, (400000).to_bytes(3, 'big')) + END)
        notes = vlq(100) + bytes([0x90, 60, 1]) + vlq(100) + bytes([60, 0]) + END
        result = extract_clip(ReadOnly(file(conductor, notes)), 100, 400)
        self.assertEqual(result.start_microseconds, Fraction(500000 * 100, 480))
        back = list(read_timeline(BytesIO(result.midi_bytes)))
        self.assertEqual([event.tick for event in back], [0, 100])
        self.assertEqual(back[1].microseconds - back[0].microseconds,
                         Fraction(250000 * 100, 480))

    def test_bad_secondary_track_is_dropped_atomically(self):
        bad = vlq(0) + bytes([0x90, 60, 1]) + vlq(10) + meta(81, b'\x01\x02\x03') + END
        good = vlq(0) + bytes([0x91, 62, 2]) + END
        data = file(END, bad, good)
        result = extract_clip(ReadOnly(data), 0, 100)
        self.assertEqual(result.dropped_tracks, (1,))
        self.assertEqual([(event.track, event.status) for event in result.events],
                         [(2, 0x91)])
        back = list(read_timeline(BytesIO(result.midi_bytes)))
        self.assertEqual([event.track for event in back], [1])

    def test_conductor_error_and_trailing_bytes_abort(self):
        broken = vlq(0) + bytes([0x90, 60, 1]) + bytes.fromhex('8181818100') + END
        with self.assertRaises(MidiError):
            extract_clip(ReadOnly(file(broken)), 0, 10)
        with self.assertRaises(MidiError):
            extract_clip(ReadOnly(file(END) + b'\x00'), 0, 10)

    def test_event_budget_counts_only_surviving_tracks(self):
        notes = b''.join(b'\x00' + bytes([0x90, 60, 1])
                         for _ in range(5)) + END
        bad = vlq(0) + bytes([0x91, 60, 1]) + bytes.fromhex('8181818100') + END
        result = extract_clip(ReadOnly(file(END, notes, bad)), 0, 10, max_events=5)
        self.assertEqual(result.dropped_tracks, (2,))
        self.assertEqual(len(result.events), 5)
        with self.assertRaises(MidiError):
            extract_clip(ReadOnly(file(END, notes, bad)), 0, 10, max_events=4)

    def test_overlong_gap_is_bridged_and_reads_back_exactly(self):
        step = 0x0FFFFFFF
        track = (vlq(0) + bytes([0x90, 60, 1])
                 + vlq(step) + meta(1, b'')
                 + vlq(step) + bytes([0x90, 60, 0]) + END)
        result = extract_clip(ReadOnly(file(END, track)), 0, 2 * step + 1)
        back = list(read_timeline(BytesIO(result.midi_bytes)))
        self.assertEqual([(event.tick, event.status, event.data) for event in back],
                         [(0, 0x90, bytes([60, 1])),
                          (2 * step, 0x90, bytes([60, 0]))])

    def test_rejects_non_integer_or_inverted_bounds(self):
        for args in ((-1, 0), (1, 0), (0, 1, True), (0, 1, 1.0)):
            with self.assertRaises((MidiError, TypeError)):
                extract_clip(ReadOnly(file(END)), *args)

    def test_peak_memory_stays_bounded_for_large_payloads(self):
        conductor = (vlq(0) + meta(1, b'x' * 2_000_000)
                     + vlq(480) + meta(81, (250000).to_bytes(3, 'big'))
                     + vlq(240) + meta(81, (500000).to_bytes(3, 'big')) + END)
        notes = (vlq(0) + bytes([0x90, 60, 1])
                 + b'\x00\xf0' + vlq(2_000_000) + b'y' * 2_000_000
                 + vlq(480) + bytes([0x90, 61, 2])
                 + bytes.fromhex('8181818100'))
        data = file(conductor, notes)
        tracemalloc.start()
        try:
            result = extract_clip(ReadOnly(data), 480, 960, max_events=4)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLessEqual(peak, 2_097_152)
        self.assertEqual(result.dropped_tracks, (1,))
        self.assertEqual(result.start_microseconds, 500000)


def track(events, end_tick=0):
    """An MTrk body from ``(delta, bytes)`` pairs plus an end-of-track marker."""
    body = b''.join(vlq(delta) + data for delta, data in events)
    return body + vlq(end_tick) + b'\xff\x2f\x00'


def smf(*tracks, division=480):
    return (b'MThd' + struct.pack('>IHHH', 6, int(len(tracks) > 1),
                                  len(tracks), division)
            + b''.join(b'MTrk' + struct.pack('>I', len(body)) + body
                       for body in tracks))


class SalvageTests(unittest.TestCase):
    def test_frames_resync_over_garbage_and_report_offsets(self):
        first = smf(track([]))
        second = smf(track([(0, bytes([0x90, 60, 1]))]), division=960)
        data = b'junk' + first + b'!!' + second + b'tail'
        result = salvage_stream(ReadOnly(data))
        self.assertIsInstance(result, SalvageResult)
        start = len(b'junk')
        second_start = start + len(first) + 2
        self.assertEqual(result.frames,
                         (FrameInfo(start, start + len(first), 480, ()),
                          FrameInfo(second_start, second_start + len(second),
                                    960, ())))
        self.assertEqual(result.corrupt_ranges,
                         ((0, start), (start + len(first), second_start),
                          (second_start + len(second), len(data))))
        self.assertEqual([(event.status, event.microseconds)
                          for event in result.events],
                         [(0x90, Fraction(0)), (0x80, Fraction(0))])

    def test_adjacent_frames_keep_notes_while_gaps_close_them(self):
        on = smf(track([(0, bytes([0x90, 60, 64]))], end_tick=480))
        off = smf(track([(0, bytes([0x80, 60, 0]))], end_tick=480))
        adjacent = salvage_stream(ReadOnly(on + off))
        self.assertEqual(adjacent.corrupt_ranges, ())
        self.assertEqual([(event.status, event.tick) for event in adjacent.events],
                         [(0x90, 0), (0x80, 1)])
        gapped = salvage_stream(ReadOnly(on + b'x' + off))
        self.assertEqual(gapped.corrupt_ranges, ((len(on), len(on) + 1),))
        self.assertEqual([(event.status, event.microseconds)
                          for event in gapped.events],
                         [(0x90, Fraction(0)), (0x80, Fraction(500000)),
                          (0x80, Fraction(500000))])

    def test_sustain_pedal_closes_by_channel_after_notes(self):
        pedal = smf(track([
            (0, bytes([0xB0, 64, 127])),
            (0, bytes([0x90, 60, 80])),
            (0, bytes([0xB1, 64, 127])),
            (0, bytes([0x91, 64, 90])),
        ], end_tick=480))
        tail = smf(track([(48, bytes([0x92, 70, 70]))], end_tick=48))
        result = salvage_stream(ReadOnly(pedal + b'y' + tail))
        closing = [(event.status, event.data) for event in result.events
                   if event.microseconds == Fraction(500000)]
        self.assertEqual(closing, [(0x80, b'<\x00'), (0xB0, b'\x40\x00'),
                                   (0x81, b'@\x00'), (0xB1, b'\x40\x00')])
        self.assertEqual(list(read_timeline(BytesIO(result.midi_bytes))),
                         result.events)

    def test_trailing_damage_closes_the_last_frame_only(self):
        body = track([(0, bytes([0x91, 60, 70]))], end_tick=960)
        result = salvage_stream(ReadOnly(smf(body, division=960) + b'\x00'))
        self.assertEqual(result.corrupt_ranges,
                         ((result.frames[0].end_offset,
                           result.frames[0].end_offset + 1),))
        self.assertEqual([(event.status, event.microseconds)
                          for event in result.events],
                         [(0x91, Fraction(0)), (0x81, Fraction(500000))])

    def test_secondary_tempo_drop_and_conductor_error_abort(self):
        conductor = track([(0, meta(0x51, (250000).to_bytes(3, 'big')))],
                          end_tick=480)
        bad_tempo = track([(0, bytes([0x91, 60, 1])),
                           (10, meta(0x51, (400000).to_bytes(3, 'big')))],
                          end_tick=20)
        good = track([(0, bytes([0x92, 62, 2]))], end_tick=20)
        result = salvage_stream(ReadOnly(smf(conductor, bad_tempo, good)))
        self.assertEqual(result.frames[0].dropped_tracks, (1,))
        self.assertEqual([(event.status, event.microseconds)
                          for event in result.events],
                         [(0x92, Fraction(0))])

        broken = track([(0, bytes([0x90, 60, 1]))]) + bytes.fromhex(
            '8181818100') + b'\xff\x2f\x00'
        # The corrupt conductor frame is skipped whole; the next frame survives.
        recovered = salvage_stream(ReadOnly(smf(broken) + smf(track([]))))
        self.assertEqual(len(recovered.frames), 1)
        self.assertEqual(recovered.events, [])

    def test_nested_complete_smf_is_not_split_out(self):
        inner = smf(track([(0, bytes([0x90, 60, 1]))]))
        outer = smf(track([(0, meta(0x01, b'x' * 4 + inner + b'y' * 4)),
                           (0, bytes([0x91, 62, 2]))]), division=960)
        result = salvage_stream(ReadOnly(outer))
        self.assertEqual(len(result.frames), 1)
        self.assertEqual(result.corrupt_ranges, ())
        self.assertEqual([event.status for event in result.events], [0x91])

    def test_auxiliary_budget_truncated_frame_and_resync(self):
        stubs = b''.join(b'AUX%d' % index + b'\x00\x00\x00\x00'
                         for index in range(9))
        over = (b'MThd' + struct.pack('>IHHH', 6, 0, 1, 480) + stubs
                + b'MTrk' + struct.pack('>I', 4) + b'\x00\xff\x2f\x00')
        with self.assertRaises(MidiError):
            salvage_stream(ReadOnly(over))
        good = smf(track([]))
        fine = (b'MThd' + struct.pack('>IHHH', 6, 0, 1, 480)
                + b''.join(b'AUX%d' % index + b'\x00\x00\x00\x00'
                           for index in range(8))
                + b'MTrk' + struct.pack('>I', 4) + b'\x00\xff\x2f\x00')
        self.assertEqual(len(salvage_stream(ReadOnly(fine)).frames), 1)
        truncated = (b'MThd' + struct.pack('>IHHH', 6, 0, 1, 480)
                     + b'MTrk' + struct.pack('>I', 4000) + b'\x00\xff\x2f\x00')
        result = salvage_stream(ReadOnly(truncated + good))
        self.assertEqual(result.frames[0].start_offset, len(truncated))

    def test_inexpressible_grid_and_invalid_arguments_raise(self):
        tempo = meta(0x51, b'\x00\x00\x01')
        low = smf(track([(0, tempo), (1, bytes([0x90, 60, 1]))], end_tick=1),
                  division=25000)
        high = smf(track([(0, tempo), (1, bytes([0x91, 62, 2]))], end_tick=1),
                   division=24999)
        with self.assertRaises(MidiError):
            salvage_stream(ReadOnly(low + high))
        with self.assertRaises(MidiError):
            salvage_stream(ReadOnly(b'not a midi file at all'))
        for kwargs in ({'max_events': True}, {'max_events': 1.5},
                       {'max_events': '8'}, {'max_events': -1}):
            with self.assertRaises(MidiError):
                salvage_stream(ReadOnly(smf(track([]))), **kwargs)

    def test_event_budget_counts_surviving_and_closing_events(self):
        notes = [(0, bytes([0x90, 60, 1]))] * 4
        first = smf(track(notes, end_tick=10))
        second = smf(track([]))
        with self.assertRaises(MidiError):
            salvage_stream(ReadOnly(first + b'x' + second), max_events=4)
        result = salvage_stream(ReadOnly(first + b'x' + second), max_events=5)
        self.assertEqual(len(result.events), 5)

    def test_archive_limit_and_reencoded_file_contract(self):
        good = smf(track([(0, bytes([0x90, 60, 1]))]), division=1200)

        class Huge:
            def __init__(self, size, frame):
                self.size = size
                self.frame = frame
                self.position = 0

            def read(self, count):
                frame_start = self.size - len(self.frame)
                if self.position < frame_start:
                    take = min(count, frame_start - self.position)
                    self.position += take
                    return b'\x00' * take
                start = self.position - frame_start
                if start >= len(self.frame):
                    return b''
                take = min(count, len(self.frame) - start)
                self.position += take
                return self.frame[start:start + take]

        with self.assertRaises(MidiError):
            salvage_stream(Huge(67_108_865, good))
        result = salvage_stream(Huge(67_108_864, good))
        self.assertEqual(len(result.frames), 1)
        kind, _, format_code, count, division = struct.unpack(
            '>4sIHHH', result.midi_bytes[:14])
        self.assertEqual((kind, format_code, count), (b'MThd', 1, 2))
        self.assertTrue(1 <= division < 32768)
        self.assertEqual(list(read_timeline(BytesIO(result.midi_bytes))),
                         result.events)
        self.assertTrue(all(event.track == 1 for event in result.events))

    def test_peak_memory_bounded_on_large_archive(self):
        blob = b'Z' * 3_800_000
        head = smf(track([(0, meta(0x51, (500000).to_bytes(3, 'big'))),
                          (1, bytes([0x90, 60, 64])),
                          (959, meta(0x01, blob))], end_tick=960),
                   division=960)
        prefix = b'\x00\x90\x3c\x40\x00\xf0'
        filler = 3_700_000 - len(prefix) - 3
        partial = (b'MThd' + struct.pack('>IHHH', 6, 0, 1, 960)
                   + b'MTrk' + struct.pack('>I', filler + 5000)
                   + prefix + vlq(filler) + b'S' * filler)
        tail = smf(track([(0, bytes([0x91, 64, 96]))], end_tick=500),
                   division=1000)
        data = b'garbage' + head + partial + tail
        tracemalloc.start()
        try:
            result = salvage_stream(ReadOnly(data), max_events=16)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLessEqual(peak, 2_097_152)
        self.assertEqual(len(result.frames), 2)
        self.assertEqual(result.frames[1].division, 1000)
        self.assertEqual(list(read_timeline(BytesIO(result.midi_bytes))),
                         result.events)
