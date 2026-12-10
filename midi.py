"""Decode a metrical Standard MIDI File into a timestamped event stream."""

from dataclasses import dataclass
from fractions import Fraction
import heapq
import struct


class MidiError(ValueError):
    pass


@dataclass(frozen=True)
class Event:
    track: int
    tick: int
    microseconds: Fraction
    status: int
    data: bytes


def exact(source, length):
    data = source.read(length)
    if len(data) != length:
        raise MidiError('truncated MIDI chunk')
    return data


class Track:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, size):
        end = self.pos + size
        if end > len(self.data):
            raise MidiError('event exceeds track boundary')
        data = self.data[self.pos:end]
        self.pos = end
        return data

    def vlq(self):
        value = 0
        for _ in range(4):
            octet = self.take(1)[0]
            value = (value << 7) | (octet & 127)
            if octet < 128:
                return value
        raise MidiError('variable-length integer exceeds four bytes')

    def events(self):
        tick, running = 0, None
        while self.pos < len(self.data):
            tick += self.vlq()
            status = self.take(1)[0]
            if status < 128:
                if running is None:
                    raise MidiError('missing channel running status')
                self.pos -= 1
                status = running
            if 128 <= status <= 239:
                running = status
                data = self.take(1 if status >> 4 in (12, 13) else 2)
                if any(octet >= 128 for octet in data):
                    raise MidiError('invalid MIDI channel data')
                yield tick, status, data
                continue
            running = None
            if status in (240, 247):
                self.take(self.vlq())
            elif status == 255:
                kind = self.take(1)[0]
                data = self.take(self.vlq())
                if kind == 47:
                    if data or self.pos != len(self.data):
                        raise MidiError('invalid end of track marker')
                    return
                if kind == 81:
                    if len(data) != 3 or int.from_bytes(data, 'big') == 0:
                        raise MidiError('invalid tempo event')
                    yield tick, status, data
            else:
                raise MidiError('unsupported system event')
        raise MidiError('missing end of track')


def numbered(data, track):
    for tick, status, payload in Track(data).events():
        yield tick, track, status, payload


def read_timeline(source):
    if exact(source, 8) != b'MThd\x00\x00\x00\x06':
        raise MidiError('expected six-byte Standard MIDI File header')
    format_code, count, division = struct.unpack('>HHH', exact(source, 6))
    if format_code not in (0, 1) or not 1 <= count <= 32 or (format_code == 0 and count != 1) or not 1 <= division < 32768:
        raise MidiError('expected metrical format 0 or 1')
    remaining = 2 << 20
    tracks = []
    for index in range(count):
        kind, size = struct.unpack('>4sI', exact(source, 8))
        if kind != b'MTrk' or size > remaining:
            raise MidiError('invalid track type or size budget')
        tracks.append(numbered(exact(source, size), index))
        remaining -= size
    if source.read(1):
        raise MidiError('trailing bytes after declared tracks')
    tempo, last, elapsed = 500000, 0, 0
    for tick, track, status, data in heapq.merge(*tracks, key=lambda event: event[:2]):
        elapsed += (tick - last) * tempo
        last = tick
        if status == 255:
            if track != 0:
                raise MidiError('tempo outside conductor track')
            tempo = int.from_bytes(data, 'big')
        else:
            yield Event(track, tick, Fraction(elapsed, division), status, data)
