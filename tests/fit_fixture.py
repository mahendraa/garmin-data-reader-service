"""Deterministic synthetic FIT data for worker tests. No recorded activities."""
import struct

from garmin_worker import fit_min as F


def definition(local, gnum, fields, dev=False):
    b = bytes([0x40 | local | (0x20 if dev else 0), 0, 0]) + struct.pack('<H', gnum) + bytes([len(fields)])
    for num, size, base in fields:
        b += bytes([num, size, base])
    return b


def make_fit(pace_s_per_km=300.0, km=5.2, pause=None):
    """1 Hz samples at constant pace. pause=(after_s, length_s) inserts a recording gap."""
    speed = 1000.0 / pace_s_per_km
    total = int(km * 1000 / speed)
    t0 = 1_800_000_000
    body = definition(0, F.MSG_RECORD, [(253, 4, 0x86), (5, 4, 0x86), (3, 1, 0x02), (0, 4, 0x85), (1, 4, 0x85)])
    body += definition(1, F.MSG_RECORD, [(5, 4, 0x86), (3, 1, 0x02)])          # no timestamp: compressed headers
    # developer-field definition on local type 2, to prove it is skipped
    body += definition(2, 999, [(0, 1, 0x02)], dev=True) + bytes([1, 0, 2, 0])  # 1 dev field: num 0, size 2, idx 0
    body += bytes([2, 7]) + b'\xaa\xbb'                                          # dev-flag data message: 1 byte + 2 dev bytes
    for i in range(total + 1):
        t = t0 + i + (pause[1] if pause and i > pause[0] else 0)
        d = i * speed
        if i == 10:   # one compressed-timestamp message (time = previous sample + 1 s)
            body += bytes([0x80 | (1 << 5) | ((t - F.FIT_EPOCH) & 0x1F)]) + struct.pack('<IB', int(d * 100), 150)
        else:
            body += bytes([0]) + struct.pack('<IIBii', t - F.FIT_EPOCH, int(d * 100), 150, 123456789, 234567890)
    body += definition(3, F.MSG_SESSION, [(9, 4, 0x86), (8, 4, 0x86), (7, 4, 0x86)])
    body += bytes([3]) + struct.pack('<III', int(total * speed * 100), total * 1000, total * 1000)
    header = struct.pack('<BBHI4s', 12, 0x20, 2000, len(body), b'.FIT')
    return header + body + b'\x00\x00'
