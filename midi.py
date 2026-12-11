"""Decode a metrical Standard MIDI File into a timestamped event stream."""

from array import array
import bisect
from dataclasses import dataclass
from fractions import Fraction
import heapq
import math
import mmap
import struct
import tempfile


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


# ---------------------------------------------------------------------------
# Salvage
#
# A recording archive may hold several complete Standard MIDI Files back to
# back, with truncated recordings, stray auxiliary chunks and plain garbage in
# between.  ``salvage_stream`` resynchronises on the earliest valid frame after
# every gap, closes dangling notes and pedals at the gaps and stitches the
# surviving frames into one exact timeline re-encodable as a single SMF.
#
# Memory stays bounded by spooling the (at most 64 MiB) archive to an
# anonymous temporary file and mapping it read-only, so candidate offsets can
# be revisited without ``seek`` on the caller's source and without copying
# multi-megabyte payloads.

_MAGIC = b'MThd\x00\x00\x00\x06'
_MAX_SPOOL = 67_108_864
_MAX_FRAME_TRACKS = 16_777_216
_MAX_AUX_BLOCKS = 8
_MAX_AUX_PAYLOAD = 1_048_576
_MAX_SALVAGE_BYTES = 2_097_152
_SALVAGE_FORMAT = 1


@dataclass(frozen=True)
class FrameInfo:
    start_offset: int
    end_offset: int
    division: int
    dropped_tracks: tuple


@dataclass(frozen=True)
class SalvageResult:
    events: list
    midi_bytes: bytes
    frames: tuple
    corrupt_ranges: tuple


def _spool(source):
    """Copy a bounded archive into an anonymous file and map it read-only."""
    handle = tempfile.TemporaryFile()
    try:
        total = 0
        while True:
            chunk = source.read(_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_SPOOL:
                raise MidiError('archive exceeds 64 MiB')
            handle.write(chunk)
        handle.flush()
        if total:
            raw = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
            view = memoryview(raw)
        else:
            raw = b''
            view = memoryview(b'')
    except BaseException:
        handle.close()
        raise
    return handle, raw, view, total


def _header_at(raw, start):
    """Validated ``(format, count, division)`` at ``start``, or ``None``."""
    if start + 14 > len(raw):
        return None
    if bytes(raw[start:start + 8]) != _MAGIC:
        return None
    format_code, count, division = struct.unpack('>HHH', raw[start + 8:start + 14])
    if format_code not in (0, 1) or not 1 <= count <= 32 or (
            format_code == 0 and count != 1) or not 1 <= division < 32768:
        return None
    return format_code, count, division


def _validate(raw, start):
    """Validate a frame at ``start``; return its layout or ``None``.

    Layout ``(end, division, dropped, tracks)`` where ``tracks`` has one
    entry per declared track: ``(offset, size, tempos)`` for a surviving
    track (``offset``/``size`` locate its body inside ``raw``) and ``None``
    for a secondary track isolated for carrying tempo events or for any
    track-syntax error.  Track 0 must parse, so its error invalidates the
    whole frame.  A frame's end is just past its last declared track.
    """
    header = _header_at(raw, start)
    if header is None:
        return None
    format_code, count, division = header
    position = start + 14
    aux_blocks = 0
    aux_total = 0
    bodies = []
    total = 0
    while len(bodies) < count:
        if position + 8 > len(raw):
            return None
        kind = raw[position:position + 4]
        size = struct.unpack('>I', raw[position + 4:position + 8])[0]
        if kind == b'MTrk':
            position += 8
            if position + size > len(raw):
                return None
            total += size
            if total > _MAX_FRAME_TRACKS:
                return None
            bodies.append((position, size))
            position += size
            continue
        if kind == b'MThd' or not all(0x20 <= octet <= 0x7E for octet in kind):
            return None
        aux_blocks += 1
        aux_total += size
        if aux_blocks > _MAX_AUX_BLOCKS or aux_total > _MAX_AUX_PAYLOAD:
            return None
        position += 8 + size
        if position > len(raw):
            return None
    conductor = _tempos(raw[bodies[0][0]:bodies[0][0] + bodies[0][1]])
    if conductor is None:
        return None
    tracks = [(bodies[0][0], bodies[0][1], conductor)]
    dropped = []
    for index in range(1, count):
        offset, size = bodies[index]
        valid, has_tempo = _scan_secondary(raw[offset:offset + size])
        if not valid or has_tempo:
            dropped.append(index)
            tracks.append(None)
        else:
            tracks.append((offset, size, ()))
    return position, division, tuple(dropped), tracks


def _locate(raw, view):
    """Leftmost-first resynchronisation: earliest valid frame after each gap.

    Only the exact eight-byte header prefix can start a frame, so searching
    for it keeps resynchronisation linear even in megabytes of noise.
    """
    size = len(view)
    located = []
    cursor = 0
    while cursor < size:
        position = raw.find(_MAGIC, cursor)
        hit = None
        while 0 <= position < size:
            if _header_at(view, position) is not None:
                frame = _validate(view, position)
                if frame is not None:
                    hit = (position, frame)
                    break
            position = raw.find(_MAGIC, position + 1)
        if hit is None:
            break
        position, (end, division, dropped, tracks) = hit
        located.append((position, end, division, dropped, tracks))
        cursor = end
    return located


def _corrupt_ranges(located, size):
    ranges = []
    cursor = 0
    for start, end, *_ in located:
        if start > cursor:
            ranges.append((cursor, start))
        cursor = end
    if cursor < size:
        ranges.append((cursor, size))
    return tuple(ranges)


def _tempos(body):
    """Tempo ``(tick, value)`` pairs of a well-formed track, else ``None``.

    A track without a closing end-of-track marker is malformed, exactly as
    ``read_timeline`` treats it.
    """
    try:
        tempos, ended = _parse_track(body)
    except MidiError:
        return None
    return tempos if ended else None


def _scan_secondary(body):
    """Return ``(valid, has_tempo)`` for a non-conductor track body."""
    try:
        found, ended = _parse_track(body, False)
    except MidiError:
        return False, False
    return ended, found is True


def _parse_track(body, collect=True):
    """Shape-check one track body, returning ``(tempos, ended)``.

    With ``collect`` false only a boolean "tempo present" marker is kept so
    that a track full of ``FF 51`` events cannot allocate a huge list before
    it is rejected.

    Payloads are skipped in place instead of sliced out, so multi-megabyte
    metadata and sys-ex blobs never become separate allocations.
    """
    size = len(body)
    position = 0
    tick = 0
    running = None
    tempos = []
    ended = False
    while position < size:
        value = 0
        for _ in range(4):
            if position >= size:
                raise MidiError('event exceeds track boundary')
            octet = body[position]
            position += 1
            value = (value << 7) | (octet & 127)
            if octet < 128:
                break
        else:
            raise MidiError('variable-length integer exceeds four bytes')
        tick += value
        if position >= size:
            raise MidiError('event exceeds track boundary')
        status = body[position]
        position += 1
        if status < 128:
            if running is None:
                raise MidiError('missing channel running status')
            position -= 1
            status = running
        if status < 240:
            running = status
            length = 1 if status >> 4 in (12, 13) else 2
            end = position + length
            if end > size:
                raise MidiError('event exceeds track boundary')
            if any(octet >= 128 for octet in body[position:end]):
                raise MidiError('invalid MIDI channel data')
            position = end
            continue
        running = None
        if status in (240, 247):
            length = 0
            for _ in range(4):
                if position >= size:
                    raise MidiError('event exceeds track boundary')
                octet = body[position]
                position += 1
                length = (length << 7) | (octet & 127)
                if octet < 128:
                    break
            else:
                raise MidiError('variable-length integer exceeds four bytes')
            if position + length > size:
                raise MidiError('event exceeds track boundary')
            position += length
        elif status == 255:
            if position >= size:
                raise MidiError('event exceeds track boundary')
            kind = body[position]
            position += 1
            length = 0
            for _ in range(4):
                if position >= size:
                    raise MidiError('event exceeds track boundary')
                octet = body[position]
                position += 1
                length = (length << 7) | (octet & 127)
                if octet < 128:
                    break
            else:
                raise MidiError('variable-length integer exceeds four bytes')
            if position + length > size:
                raise MidiError('event exceeds track boundary')
            if kind == 47:
                if length or position != size:
                    raise MidiError('invalid end of track marker')
                ended = True
                break
            if kind == 81:
                if length != 3:
                    raise MidiError('invalid tempo event')
                value = (body[position] << 16) | (body[position + 1] << 8) \
                    | body[position + 2]
                if value == 0:
                    raise MidiError('invalid tempo event')
                if collect:
                    tempos.append((tick, value))
                else:
                    tempos = True
            position += length
        else:
            raise MidiError('unsupported system event')
    return tempos, ended


class _Harvest:
    """Channel events of one surviving frame in original file-track order."""

    __slots__ = ('ticks', 'track', 'order', 'status', 'payload',
                 'stamps', 'end', '_next', 'cap')

    def __init__(self):
        self.cap = 0x7FFFFFFF
        self.ticks = array('Q')
        self.track = array('B')
        self.order = array('I')
        self.status = bytearray()
        self.payload = bytearray()
        self.stamps = []
        self.end = 0
        self._next = 0

    def __len__(self):
        return len(self.status)

    def append(self, tick, track_id, status, data, stamp):
        if len(self.status) >= self.cap:
            raise MidiError('salvage exceeds event budget')
        self.ticks.append(tick)
        self.track.append(track_id)
        self.order.append(self._next)
        self._next += 1
        self.status.append(status)
        self.payload.append(data[0])
        self.payload.append(data[1] if len(data) > 1 else 0)
        self.stamps.append(stamp)

    def data(self, index):
        offset = index * 2
        if self.status[index] >> 4 in (12, 13):
            return bytes(self.payload[offset:offset + 1])
        return bytes(self.payload[offset:offset + 2])

    def ranking(self):
        """Indices ordered by ``(tick, original track, within-track order)``."""
        return sorted(range(len(self)), key=lambda index: (
            self.ticks[index], self.track[index], self.order[index]))


class _Speed:
    """Exact per-frame speed map; several tempos at one tick keep the last."""

    __slots__ = ('starts', 'rates', 'cumulative', '_division')

    def __init__(self, tempos, division):
        merged = {}
        for tick, value in tempos:
            merged[tick] = value
        self.starts = []
        self.rates = []
        self.cumulative = []
        cumulative = Fraction(0)
        current_tick = 0
        current_rate = 500000
        for tick in sorted(merged):
            if tick > current_tick:
                cumulative += Fraction((tick - current_tick) * current_rate,
                                       division)
                current_tick = tick
            current_rate = merged[tick]
            self.starts.append(tick)
            self.rates.append(current_rate)
            self.cumulative.append(cumulative)
        self._division = division

    def at(self, tick):
        division = self._division
        if not self.starts or tick < self.starts[0]:
            return Fraction(tick * 500000, division)
        index = bisect.bisect_right(self.starts, tick) - 1
        return self.cumulative[index] + Fraction(
            (tick - self.starts[index]) * self.rates[index], division)


def _events(body, speed, track_id, store):
    """Append one track's channel events, stamped relative to the frame."""
    size = len(body)
    position = 0
    tick = 0
    running = None
    while position < size:
        value = 0
        for _ in range(4):
            octet = body[position]
            position += 1
            value = (value << 7) | (octet & 127)
            if octet < 128:
                break
        else:
            raise MidiError('variable-length integer exceeds four bytes')
        tick += value
        if position >= size:
            raise MidiError('event exceeds track boundary')
        status = body[position]
        position += 1
        if status < 128:
            position -= 1
            status = running
        if status < 240:
            running = status
            length = 1 if status >> 4 in (12, 13) else 2
            data = bytes(body[position:position + length])
            position += length
            store.append(tick, track_id, status, data, speed.at(tick))
            continue
        running = None
        if status in (240, 247):
            length = 0
            for _ in range(4):
                octet = body[position]
                position += 1
                length = (length << 7) | (octet & 127)
                if octet < 128:
                    break
            else:
                raise MidiError('variable-length integer exceeds four bytes')
            position += length
        else:
            kind = body[position]
            position += 1
            length = 0
            for _ in range(4):
                octet = body[position]
                position += 1
                length = (length << 7) | (octet & 127)
                if octet < 128:
                    break
            else:
                raise MidiError('variable-length integer exceeds four bytes')
            position += length
            if kind == 47:
                # Only the end-of-track marker fixes a track's last tick.
                if tick > store.end:
                    store.end = tick
                break


def _harvest(raw, tracks, division, budget=None):
    """Collect a frame's surviving events and its exact microsecond duration."""
    store = _Harvest()
    if budget is not None:
        store.cap = budget
    speed = _Speed(tracks[0][2], division)
    for track_id, entry in enumerate(tracks):
        if entry is not None:
            offset, size, _ = entry
            _events(raw[offset:offset + size], speed, track_id, store)
    return store, speed.at(store.end)


def _silence(active, held):
    """Sorted closure for the frames that follow a corrupt gap.

    Returns ``(status, data)`` pairs: ascending channel, then ascending note
    offs for that channel, then the channel's sustain-pedal release.
    """
    per_channel = {}
    for (channel, note) in active:
        per_channel.setdefault(channel, []).append(note)
    closing = []
    for channel in sorted(set(per_channel) | held):
        for note in sorted(per_channel.get(channel, ())):
            closing.append((0x80 | channel, bytes((note, 0))))
        if channel in held:
            closing.append((0xB0 | channel, b'\x40\x00'))
    return closing


def _release(active, held):
    """Sorted closure of the dangling state at a gap, then reset it."""
    closing = _silence(active, held)
    active.clear()
    held.clear()
    return closing


def _track(active, held, status, data):
    """Update the sounding-note and sustain-pedal state with one event."""
    kind = status >> 4
    if kind == 9:
        key = (status & 15, data[0])
        if data[1] > 0:
            active[key] = True
        else:
            active.pop(key, None)
    elif kind == 8:
        active.pop((status & 15, data[0]), None)
    elif kind == 11 and data[0] == 64:
        if data[1] >= 64:
            held.add(status & 15)
        else:
            held.discard(status & 15)


def _grid(stamps):
    """Exact ``(division, tempo)`` reproducing all stamps, or ``None``.

    Every stamp must equal ``tick * tempo / division`` on one grid with
    ``1 <= division < 32768`` and a positive 3-byte tempo word.  The smallest
    candidate division is the lcm of the reduced denominators; on it each
    stamp becomes a whole tick count at tempo 1.  Any tempo dividing every
    scaled tick count is exact, so their gcd (reduced to fit three bytes)
    keeps the ticks — and their VLQs — small.
    """
    values = [Fraction(value) for value in stamps]
    if any(value < 0 for value in values):
        return None
    division = 1
    for value in values:
        denominator = value.denominator
        division = division * denominator // math.gcd(division, denominator)
        if division >= 32768:
            return None
    divisor = 0
    for value in values:
        scaled = value * division
        if scaled.denominator != 1:
            return None
        divisor = math.gcd(divisor, scaled.numerator)
    tempo = _word(divisor)
    if tempo is None:
        return None
    return division, tempo


def _word(divisor):
    """A divisor of ``divisor`` that fits a positive 3-byte tempo word.

    Any tempo dividing every scaled tick count is exact; the gcd keeps ticks
    as small as possible, but only values that fit ``0xFFFFFF`` may be used.
    Strip small prime factors from an oversized gcd; failing that, tempo 1
    always remains exact.
    """
    if 1 <= divisor <= 0xFFFFFF:
        return divisor
    if divisor <= 0:
        return 1
    value = divisor
    for factor in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        while value > 0xFFFFFF and value % factor == 0:
            value //= factor
        if value <= 0xFFFFFF:
            return value
    return 1


class _Sink:
    """Spool a synthesised track body to disk, bridging over-long tick gaps.

    The body is never held in memory, and a delta beyond one four-byte VLQ is
    crossed with empty text metas so the encoded timeline decodes identically.
    """

    __slots__ = ('file', 'length', 'previous')

    def __init__(self):
        self.file = tempfile.TemporaryFile()
        self.length = 0
        self.previous = 0

    def emit(self, tick, status, data):
        while tick - self.previous > _MAX_VLQ:
            self._write(_vlq(_MAX_VLQ) + b'\xff\x01\x00')
            self.previous += _MAX_VLQ
        self._write(_vlq(tick - self.previous) + bytes((status,)) + data)
        self.previous = tick

    def _write(self, data):
        self.file.write(data)
        self.length += len(data)

    def finish(self):
        self._write(b'\x00\xff\x2f\x00')
        self.file.flush()
        self.file.seek(0)
        return self.file


def _package(handle, length, division, tempo):
    """Wrap the spooled track body in a two-track format-1 SMF."""
    try:
        conductor = (b'\x00\xff\x51\x03' + tempo.to_bytes(3, 'big')
                     + b'\x00\xff\x2f\x00')
        if length + len(conductor) > _MAX_SALVAGE_BYTES:
            raise MidiError('salvage exceeds track size budget')
        parts = [b'MThd' + struct.pack('>IHHH', 6, _SALVAGE_FORMAT, 2,
                                       division),
                 b'MTrk' + struct.pack('>I', len(conductor)) + conductor,
                 b'MTrk' + struct.pack('>I', length)]
        while True:
            chunk = handle.read(_CHUNK)
            if not chunk:
                break
            parts.append(chunk)
        return b''.join(parts)
    finally:
        handle.close()


def _stamps(plan):
    """Every microsecond value the synthesised timeline has to reproduce."""
    base = Fraction(0)
    for store, duration, gap in plan:
        if gap:
            yield base + duration
        for stamp in store.stamps:
            yield base + stamp
        base += duration


def _tick(stamp, division, tempo):
    """Exact tick for ``stamp`` on the chosen grid, or ``MidiError``."""
    scaled = stamp * division
    if scaled.denominator != 1 or scaled.numerator % tempo:
        raise MidiError('timeline cannot be represented exactly')
    return scaled.numerator // tempo


def _build(raw, located, corrupt, max_events):
    """Synthesise the timeline and its encoded SMF from the located frames."""
    starts = {left for left, _ in corrupt}
    plan = []
    budget = max_events
    for start, end, division, dropped, tracks in located:
        store, duration = _harvest(raw, tracks, division, budget)
        budget -= len(store)
        if budget < 0:
            raise MidiError('salvage exceeds event budget')
        plan.append((store, duration, end in starts))

    pair = _grid(_stamps(plan))
    if pair is None:
        raise MidiError('timeline cannot be represented exactly')
    division, tempo = pair

    events = []
    sink = _Sink()
    try:
        base = Fraction(0)
        tick = 0
        active = {}
        held = set()
        following = False
        for store, duration, gap in plan:
            block = []
            if following:
                block.extend((base, -1, status, data)
                             for status, data in _release(active, held))
            block.extend((base + store.stamps[index], index,
                          store.status[index], store.data(index))
                         for index in store.ranking())
            block.sort(key=lambda item: (item[0], item[1]))
            for stamp, _order, status, data in block:
                at = _tick(stamp, division, tempo)
                if at < tick:
                    raise MidiError('timeline cannot be represented exactly')
                if len(events) >= max_events:
                    raise MidiError('salvage exceeds event budget')
                sink.emit(at, status, data)
                events.append(Event(1, at, stamp, status, data))
                tick = at
            for index in store.ranking():
                _track(active, held, store.status[index], store.data(index))
            base += duration
            following = gap
        if following:
            at = _tick(base, division, tempo)
            if at < tick:
                raise MidiError('timeline cannot be represented exactly')
            for status, data in _release(active, held):
                if len(events) >= max_events:
                    raise MidiError('salvage exceeds event budget')
                sink.emit(at, status, data)
                events.append(Event(1, at, base, status, data))
            tick = at
        handle = sink.finish()
        return events, _package(handle, sink.length, division, tempo)
    except BaseException:
        sink.file.close()
        raise


def salvage_stream(source, *, max_events=8192):
    """Recover every intact frame from a concatenated, possibly damaged archive.

    Scans the archive (at most 64 MiB) leftmost-first, keeping each earliest
    valid Standard MIDI File frame, stitching the survivors into one exact
    timeline, closing dangling notes and pedals where a corrupt gap follows a
    frame, and re-encoding the result as a two-track format-1 SMF.
    """
    if isinstance(max_events, bool) or not isinstance(max_events, int):
        raise MidiError('max_events must be an integer')
    if max_events < 0:
        raise MidiError('invalid event budget')
    handle, raw, view, size = _spool(source)
    try:
        located = _locate(raw, view)
        if not located:
            raise MidiError('no valid frame recovered')
        corrupt = _corrupt_ranges(located, size)
        events, midi_bytes = _build(view, located, corrupt, max_events)
        frames = tuple(FrameInfo(start, end, division, dropped)
                       for start, end, division, dropped, _ in located)
        return SalvageResult(events, midi_bytes, frames, corrupt)
    finally:
        # ``located`` holds only integer offsets, so no buffer slice outlives
        # the mapping; release the view before closing the raw map.
        try:
            view.release()
        except ValueError:
            pass
        if raw:
            try:
                raw.close()
            except BufferError:
                pass
        handle.close()
