"""Decode a metrical Standard MIDI File into a timestamped event stream."""

from array import array
import bisect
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


# ---------------------------------------------------------------------------
# Clipping


@dataclass(frozen=True)
class ClipResult:
    events: list
    midi_bytes: bytes
    dropped_tracks: tuple
    start_microseconds: Fraction


class _Truncated(MidiError):
    """The source ended inside a chunk declared by a chunk header."""


_MAX_TRACK_TOTAL = 16_777_216
_MAX_CLIP_TOTAL = 2_097_152
_MAX_VLQ = 0x0FFFFFFF
_CHUNK = 65536


class _Stream:
    """Forward-only reader for sources that expose only ``read(n)``."""

    __slots__ = ('source', 'buf', 'pos')

    def __init__(self, source):
        self.source = source
        self.buf = b''
        self.pos = 0

    def _available(self):
        return len(self.buf) - self.pos

    def _fill(self, need):
        parts = []
        have = self._available()
        if have:
            parts.append(self.buf[self.pos:])
            self.pos = len(self.buf)
        total = have
        while total < need:
            chunk = self.source.read(_CHUNK)
            if not chunk:
                break
            parts.append(chunk)
            total += len(chunk)
        if parts:
            self.buf = parts[0] if len(parts) == 1 else b''.join(parts)
            self.pos = 0
        return total

    def read_exact(self, size):
        if self._available() < size:
            self._fill(size)
        if self._available() < size:
            self.pos = len(self.buf)
            raise _Truncated('truncated MIDI chunk')
        data = self.buf[self.pos:self.pos + size]
        self.pos += size
        return data

    def skip(self, size):
        available = self._available()
        if size <= available:
            self.pos += size
            return
        size -= available
        self.pos = len(self.buf)
        while size:
            chunk = self.source.read(min(_CHUNK, size))
            if not chunk:
                raise _Truncated('truncated MIDI chunk')
            size -= len(chunk)

    def has_bytes(self):
        return bool(self._available()) or bool(self.source.read(1))


class _Chunk:
    """A bounded view over one ``MTrk`` payload."""

    __slots__ = ('stream', 'size', 'pos')

    def __init__(self, stream, size):
        self.stream = stream
        self.size = size
        self.pos = 0

    def take(self, size):
        if self.pos + size > self.size:
            raise MidiError('event exceeds track boundary')
        self.pos += size
        return self.stream.read_exact(size)

    def skip(self, size):
        if self.pos + size > self.size:
            raise MidiError('event exceeds track boundary')
        self.pos += size
        self.stream.skip(size)

    def vlq(self):
        value = 0
        for _ in range(4):
            octet = self.take(1)[0]
            value = (value << 7) | (octet & 127)
            if octet < 128:
                return value
        raise MidiError('variable-length integer exceeds four bytes')


class _Store:
    """Compact per-track window event storage (append-only until measured).

    Once ``limit`` events are held further appends are ignored and
    ``overflow`` is set; such a track cannot appear in a valid clip, but it
    still has to be scanned so a later syntax error or tempo meta can drop it.
    """

    __slots__ = ('ticks', 'statuses', 'payload', 'limit', 'overflow')

    def __init__(self, limit):
        self.ticks = array('Q')
        self.statuses = bytearray()
        self.payload = bytearray()
        self.limit = limit
        self.overflow = False

    def append(self, tick, status, data):
        if len(self.statuses) >= self.limit:
            self.overflow = True
            return
        self.ticks.append(tick)
        self.statuses.append(status)
        self.payload.append(data[0])
        self.payload.append(data[1] if len(data) > 1 else 0)

    def __len__(self):
        return len(self.statuses)

    def get(self, index):
        status = self.statuses[index]
        offset = index * 2
        length = 1 if status >> 4 in (12, 13) else 2
        data = bytes(self.payload[offset:offset + length])
        return self.ticks[index], status, data


def _scan_track(chunk, track, start_tick, end_tick, limit):
    """Validate a whole track and collect what a clip needs.

    Returns ``(tempos, window, state)`` where ``tempos`` holds ``(tick, tempo)``
    pairs, ``window`` a compact store of the channel events inside
    ``[start_tick, end_tick)`` and ``state`` the implicit channel state carried
    across ``start_tick``.  Raises ``MidiError`` for any track syntax error.
    """
    tick, running = 0, None
    tempos = []
    window = _Store(limit)
    programs = {}
    controls = {}
    bends = {}
    end_seen = False
    while chunk.pos < chunk.size:
        tick += chunk.vlq()
        status = chunk.take(1)[0]
        if status < 128:
            if running is None:
                raise MidiError('missing channel running status')
            chunk.pos -= 1
            chunk.stream.pos -= 1
            status = running
        if 128 <= status <= 239:
            running = status
            length = 1 if status >> 4 in (12, 13) else 2
            data = chunk.take(length)
            if any(value >= 128 for value in data):
                raise MidiError('invalid MIDI channel data')
            kind = status >> 4
            if tick < start_tick:
                if kind == 12:
                    programs[status & 15] = data
                elif kind == 11:
                    controls[(status & 15, data[0])] = data
                elif kind == 14:
                    bends[status & 15] = data
            elif tick < end_tick:
                window.append(tick, status, data)
            continue
        running = None
        if status in (240, 247):
            chunk.skip(chunk.vlq())
        elif status == 255:
            kind = chunk.take(1)[0]
            size = chunk.vlq()
            if kind == 47:
                if size or chunk.pos != chunk.size:
                    raise MidiError('invalid end of track marker')
                end_seen = True
                break
            if kind == 81:
                if size != 3:
                    raise MidiError('invalid tempo event')
                data = chunk.take(3)
                value = int.from_bytes(data, 'big')
                if value == 0:
                    raise MidiError('invalid tempo event')
                tempos.append((tick, value))
            else:
                chunk.skip(size)
        else:
            raise MidiError('unsupported system event')
    if not end_seen:
        raise MidiError('missing end of track')
    return tempos, window, (programs, controls, bends)


class _TempoMap:
    def __init__(self, tempos, division):
        by_tick = {}
        for tick, tempo in tempos:
            by_tick[tick] = tempo
        self.division = division
        self.starts = []
        self.tempos = []
        self.cumulative = []
        current_tick = 0
        current_tempo = 500000
        micros = Fraction(0)
        for tick in sorted(by_tick):
            if tick > current_tick:
                micros += Fraction((tick - current_tick) * current_tempo, division)
                current_tick = tick
            current_tempo = by_tick[tick]
            self.starts.append(tick)
            self.tempos.append(current_tempo)
            self.cumulative.append(micros)

    def at(self, tick):
        if not self.starts or tick < self.starts[0]:
            return Fraction(tick * 500000, self.division)
        index = bisect.bisect_right(self.starts, tick) - 1
        start = self.starts[index]
        micros = self.cumulative[index]
        return micros + Fraction((tick - start) * self.tempos[index], self.division)

    def effective(self, tick):
        """Tempo in force at ``tick`` (events at ``tick`` included)."""
        if not self.starts:
            return 500000
        index = bisect.bisect_right(self.starts, tick) - 1
        if index < 0:
            return 500000
        return self.tempos[index]


def _vlq(value):
    out = bytearray([value & 127])
    value >>= 7
    while value:
        out.append((value & 127) | 128)
        value >>= 7
    out.reverse()
    return bytes(out)


def _encoded_track(entries):
    """Encode ``(tick, status, data)`` entries (sorted ticks) as an MTrk body.

    A meta placeholder bridges gaps beyond one VLQ, keeping the decoded
    timeline identical.
    """
    body = bytearray()
    previous = 0
    for tick, status, data in entries:
        while tick - previous > _MAX_VLQ:
            body += _vlq(_MAX_VLQ) + b'\xff\x01\x00'
            previous += _MAX_VLQ
        body += _vlq(tick - previous)
        previous = tick
        if status == 255:
            body += b'\xff\x51\x03' + data
        else:
            body.append(status)
            body += data
    body += b'\x00\xff\x2f\x00'
    return bytes(body)


def _injections(store, state, start_tick):
    programs, controls, bends = state
    overridden_programs = set()
    overridden_controls = set()
    overridden_bends = set()
    for index in range(len(store)):
        tick, status, data = store.get(index)
        if tick != start_tick:
            continue
        kind = status >> 4
        channel = status & 15
        if kind == 12:
            overridden_programs.add(channel)
        elif kind == 11:
            overridden_controls.add((channel, data[0]))
        elif kind == 14:
            overridden_bends.add(channel)
    items = []
    for channel in programs:
        if channel not in overridden_programs:
            items.append(((channel, 0, 0), 0xC0 | channel, programs[channel]))
    for (channel, controller) in controls:
        if (channel, controller) not in overridden_controls:
            items.append(((channel, 1, controller), 0xB0 | channel,
                          controls[(channel, controller)]))
    for channel in bends:
        if channel not in overridden_bends:
            items.append(((channel, 2, 0), 0xE0 | channel, bends[channel]))
    items.sort(key=lambda item: item[0])
    return [(0, status, data) for _, status, data in items]


def extract_clip(source, start_tick, end_tick, *, max_events=8192):
    for value, name in ((start_tick, 'start_tick'), (end_tick, 'end_tick'),
                        (max_events, 'max_events')):
        if isinstance(value, bool) or not isinstance(value, int):
            raise MidiError('%s must be an integer' % name)
    if not 0 <= start_tick <= end_tick or max_events < 0:
        raise MidiError('invalid clip bounds')

    stream = _Stream(source)
    if stream.read_exact(8) != b'MThd\x00\x00\x00\x06':
        raise MidiError('expected six-byte Standard MIDI File header')
    format_code, count, division = struct.unpack('>HHH', stream.read_exact(6))
    if format_code not in (0, 1) or not 1 <= count <= 32 or (
            format_code == 0 and count != 1) or not 1 <= division < 32768:
        raise MidiError('expected metrical format 0 or 1')

    budget = _MAX_TRACK_TOTAL
    tracks = []  # (index, window, state) for surviving tracks
    dropped = []
    tempos0 = []
    seen_events = 0
    for index in range(count):
        limit = max_events - seen_events
        kind, size = struct.unpack('>4sI', stream.read_exact(8))
        if kind != b'MTrk' or size > budget:
            raise MidiError('invalid track type or size budget')
        budget -= size
        chunk = _Chunk(stream, size)
        try:
            tempos, window, state = _scan_track(
                chunk, index, start_tick, end_tick, limit)
        except _Truncated:
            raise
        except MidiError:
            if index == 0:
                raise
            chunk.skip(chunk.size - chunk.pos)
            dropped.append(index)
            continue
        if index == 0:
            tempos0 = tempos
            tracks.append((index, window, state))
            seen_events += len(window)
        elif tempos:
            dropped.append(index)
        else:
            tracks.append((index, window, state))
            seen_events += len(window)
    if stream.has_bytes():
        raise MidiError('trailing bytes after declared tracks')

    if any(window.overflow for _, window, _ in tracks):
        raise MidiError('clip exceeds event budget')

    tempo_map = _TempoMap(tempos0, division)
    start_microseconds = tempo_map.at(start_tick)

    ordered = []
    for index, window, state in tracks:
        for position in range(len(window)):
            tick, status, data = window.get(position)
            ordered.append((tick, index, status, data))
    ordered.sort(key=lambda item: (item[0], item[1]))
    events = [Event(track, tick, tempo_map.at(tick), status, data)
              for tick, track, status, data in ordered]

    bodies = []
    for index, window, state in tracks:
        entries = _injections(window, state, start_tick)
        entries.extend((tick - start_tick, status, data)
                       for tick, status, data in
                       (window.get(position)
                        for position in range(len(window))))
        if index == 0:
            entries.append((0, 255,
                            tempo_map.effective(start_tick).to_bytes(3, 'big')))
            for tick, tempo in tempos0:
                if start_tick < tick < end_tick:
                    entries.append((tick - start_tick, 255,
                                    tempo.to_bytes(3, 'big')))
        entries.sort(key=lambda item: item[0])
        bodies.append(_encoded_track(entries))

    if sum(len(body) for body in bodies) > _MAX_CLIP_TOTAL:
        raise MidiError('clip exceeds track size budget')
    header = b'MThd' + struct.pack(
        '>IHHH', 6, format_code, len(bodies), division)
    midi_bytes = header + b''.join(
        b'MTrk' + struct.pack('>I', len(body)) + body for body in bodies)
    return ClipResult(events, midi_bytes, tuple(dropped), start_microseconds)

