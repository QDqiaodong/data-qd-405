# Standard MIDI event timeline reader

`midi.read_timeline(stream)` delivers MIDI channel events with their track, tick and exact rational microsecond time. The reader supports metrical format 0 and 1, conductor tempo events in track zero, running channel status and up to 2 MiB of track bytes. Equal ticks preserve file-track order. Other meta events and system exclusive events are skipped. Each track requires an end marker. The API provides a timeline for offline production and inspection, with no live playback. Exhaust the iterator to validate every event.

Python 3.11 standard library. `sample.py` contains a synthetic tempo change and note track. The demo reports `0`, `500000` and `1500000` µs and rejects a truncated track.

```sh
python3 -B -m unittest -v
python3 -B demo.py
```
