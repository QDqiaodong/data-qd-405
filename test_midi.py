from fractions import Fraction
from io import BytesIO
import unittest

from midi import MidiError, read_timeline
from sample import END, file, fixture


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
