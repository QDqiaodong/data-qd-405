"""Original tempo and note tracks for a synthetic test timeline."""

import struct

END = bytes.fromhex('00ff2f00')


def file(*tracks, division=480):
    return b'MThd' + struct.pack('>IHHH', 6, int(len(tracks) > 1), len(tracks), division) + b''.join(
        b'MTrk' + struct.pack('>I', len(track)) + track for track in tracks)


def fixture():
    conductor = bytes.fromhex('00ff510307a120 8360ff51030f4240') + END
    notes = bytes.fromhex('00903c40 83603c00 8360914040') + END
    return file(conductor, notes)
