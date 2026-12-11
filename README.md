# Standard MIDI event timeline reader

`midi.read_timeline(stream)` delivers MIDI channel events with their track, tick and exact rational microsecond time. The reader supports metrical format 0 and 1, conductor tempo events in track zero, running channel status and up to 2 MiB of track bytes. Equal ticks preserve file-track order. Other meta events and system exclusive events are skipped. Each track requires an end marker. The API provides a timeline for offline production and inspection, with no live playback. Exhaust the iterator to validate every event.

`midi.extract_clip(stream, start_tick, end_tick, *, max_events=8192)` isolates a window of that timeline from a larger file. The source only needs `read(n)`. Tracks are parsed one at a time with a 16 MiB total payload budget. A format 1 secondary track that is corrupt or carries a tempo event is dropped atomically, recorded in `ClipResult.dropped_tracks`; the rest of the file is still read, and a conductor-track error aborts the whole call. The result carries the surviving window events, the exact tempo-derived start time and a compact standard MIDI file (at most 2 MiB) with the original format and division, the conductor track at tick zero, and the program/controller/pitch-bend state needed to replay the window on its own. Re-reading that file with `read_timeline` yields the window events relative to the clip start.

Python 3.11 standard library. `sample.py` contains a synthetic tempo change and note track. The demo reports `0`, `500000` and `1500000` µs and rejects a truncated track.

```sh
python3 -B -m unittest -v
python3 -B demo.py
```
