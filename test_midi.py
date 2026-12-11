from fractions import Fraction
from io import BytesIO
import struct
import tracemalloc
import unittest

from midi import ClipResult, MidiError, extract_clip, read_timeline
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
