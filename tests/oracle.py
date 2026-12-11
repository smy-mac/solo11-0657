"""Reference SPB1 reader and deliberately direct per-sample interpreter."""
import binascii
from io import BytesIO


GOLDEN = bytes.fromhex(
    '535042310100020002000000080000003b000000000000000b0004000000010001d00f0100'
    '0d00000080010000010200000400010d0000000001000001020000040001000000000700'
    '0000040000000700ffff9352da0c'
)
PCM = bytes.fromhex('0000fa00e8030000e803fa0000000000')


def interpret(data):
    source = BytesIO(data)

    def read(length, signed=False, stream=source):
        raw = stream.read(length)
        assert len(raw) == length
        return int.from_bytes(raw, 'little', signed=signed)

    def delta(stream):
        digits = []
        while True:
            digit = read(1, stream=stream)
            digits.append(digit % 128)
            if digit < 128:
                break
        encoded = sum(d * 128 ** i for i, d in enumerate(digits))
        return (-1 - encoded // 2) if encoded % 2 else encoded // 2

    assert source.read(4) == b'SPB1'
    w, p, e = read(2), read(2), read(4)
    samples, length = read(4), read(4)
    assert read(4) == 0 and len(data) == 28 + length
    tables, patches, events = [], [], []
    for _ in range(w):
        record = BytesIO(source.read(read(2)))
        size = read(2, stream=record)
        values = [read(2, True, record)]
        while len(values) < size:
            run = read(1, stream=record)
            step = delta(record)
            for _ in range(run):
                values.append(values[-1] + step)
        assert len(values) == size and not record.read(1)
        tables.append(values)
    for _ in range(p):
        record = BytesIO(source.read(read(2)))
        wave, step = read(2, stream=record), read(4, stream=record)
        length, release, initial = (read(size, stream=record) for size in (1, 1, 2))
        segments = []
        duration = 0
        for _ in range(length):
            duration += delta(record)
            segments.append([duration, read(2, stream=record)])
        assert not record.read(1)
        patches.append([wave, step, initial, release, segments])
    for _ in range(e):
        events.append([read(4), read(2), read(2)])
    assert read(4) == binascii.crc32(data[:-4]) and not source.read(1)
    return [['samples', samples], *[['wave', wave] for wave in tables],
            *[['patch', *patch] for patch in patches], *[['event', *event] for event in events]]


def synthesize(rows):
    tables = [row[1] for row in rows if row[0] == 'wave']
    patches = [row[1:] for row in rows if row[0] == 'patch']
    events = {}
    for tag, *fields in rows:
        if tag == 'event':
            tick, note, selector = fields
            events.setdefault(tick, []).append((note, selector))

    def gain(patch, age):
        _, _, start, _, envelope = patches[patch]
        for duration, end in envelope:
            if age < duration:
                return (start * (duration - age) + end * age) // duration
            age -= duration
            start = end
        return start

    active = {}
    data = bytearray()
    for tick in range(rows[0][1]):
        for channel, (_, patch, _, off) in tuple(active.items()):
            if off is not None and tick >= off + patches[patch][3]:
                del active[channel]
        for note, patch in events.get(tick, ()):
            if patch == 65535:
                for channel, (held, selected, onset, off) in active.items():
                    if held == note and off is None:
                        active[channel] = held, selected, onset, tick
                        break
            else:
                free = set(range(8)) - active.keys()
                if free:
                    channel = min(free)
                else:
                    tails = [(off, i) for i, (_, _, _, off) in active.items() if off is not None]
                    _, channel = min(tails or [(onset, i) for i, (_, _, onset, _) in active.items()])
                active[channel] = note, patch, tick, None
        mixed = 0
        for _, patch, onset, off in active.values():
            wave, step, _, release, _ = patches[patch]
            table = tables[wave]
            index = (tick - onset) * step % (256 * len(table))
            a, fraction = index // 256, index % 256
            left, right = table[a], table[(a + 1) % len(table)]
            sample = left + (right - left) * fraction // 256
            amplitude = (gain(patch, tick - onset) if off is None else
                         gain(patch, off - onset) * (off + release - tick) // release)
            mixed += sample * amplitude // 256
        data.extend(sorted((-32768, mixed, 32767))[1].to_bytes(2, 'little', signed=True))
    return bytes(data)
