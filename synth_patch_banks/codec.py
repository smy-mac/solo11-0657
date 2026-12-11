import struct
import zlib
from itertools import groupby, pairwise

from .model import Bank, Patch, SPBError, Wave, counts, event_check, integer, require, validate

BLOCK = 65536
HEADER = struct.Struct('<4sHHIIII')


def write_all(sink, data):
    view = memoryview(data)
    for start in range(0, len(view), BLOCK):
        part = view[start:start + BLOCK]
        while part:
            n = sink.write(part)
            require(type(n) is int and 0 < n <= len(part), 'write-progress')
            part = part[n:]


def delta_bytes(delta):
    value = 2 * delta if delta >= 0 else -2 * delta - 1
    data = bytearray()
    while value >= 128:
        data.append((value & 127) | 128)
        value >>= 7
    data.append(value)
    return data


def encode(bank, sink):
    ids = validate(bank)
    records = []
    for wave in bank.waves:
        values = wave.samples
        body = bytearray(struct.pack('<Hh', len(values), values[0]))
        for delta, group in groupby(b - a for a, b in pairwise(values)):
            remaining = sum(1 for _ in group)
            wire = delta_bytes(delta)
            while remaining:
                run = min(remaining, 255)
                body.append(run)
                body.extend(wire)
                remaining -= run
        records.append(struct.pack('<H', len(body)) + body)
    for patch in bank.patches:
        body = bytearray(struct.pack('<HIBBH', ids[patch.wave], patch.step,
                                     len(patch.segments), patch.release, patch.initial))
        old = 0
        for duration, gain in patch.segments:
            body.extend(delta_bytes(duration - old))
            body.extend(struct.pack('<H', gain))
            old = duration
        records.append(struct.pack('<H', len(body)) + body)
    size = sum(map(len, records)) + 8 * len(bank.events)
    header = HEADER.pack(b'SPB1', len(bank.waves), len(bank.patches), len(bank.events),
                         bank.samples, size, 0)
    write_all(sink, header)
    crc = zlib.crc32(header)
    for data in records:
        crc = zlib.crc32(data, crc)
        write_all(sink, data)
    events = b''.join(struct.pack('<IHH', *event) for event in bank.events)
    write_all(sink, events)
    crc = zlib.crc32(events, crc)
    write_all(sink, struct.pack('<I', crc))


class Decoder:
    """Consume bounded fields and release a bank only after the caller confirms EOF."""

    def __init__(self):
        self.reset()

    def reset(self):
        if hasattr(self, '_parser'):
            self._parser.close()
        self._offset = self._crc = 0
        self._state = 'active'
        self._pending = bytearray()
        self._result = None
        self._parser = self._parse()
        self._need = next(self._parser)

    def _fail(self):
        self._state = 'failed'
        self._parser.close()
        self._pending.clear()
        self._result = None

    def feed(self, data):
        require(self._state == 'active', 'decoder-state')
        try:
            view = memoryview(data).cast('B')
            index = 0
            while index < len(view):
                require(self._need > 0, 'trailing-data', self._offset)
                amount = min(self._need - len(self._pending), len(view) - index, BLOCK)
                self._pending.extend(view[index:index + amount])
                index += amount
                self._offset += amount
                if len(self._pending) == self._need:
                    field = self._pending
                    self._pending = bytearray()
                    try:
                        self._need = self._parser.send(field)
                    except StopIteration as done:
                        self._result = done.value
                        self._need = 0
        except Exception:
            self._fail()
            raise

    def finish(self):
        require(self._state == 'active', 'decoder-state')
        if self._need:
            self._fail()
            raise SPBError('truncated', self._offset)
        self._state = 'finished'
        result, self._result = self._result, None
        return result

    def _take(self, size, end=None, checksum=True):
        if end is not None:
            require(self._offset + size <= end, 'record-boundary', end)
        data = yield size
        if checksum:
            self._crc = zlib.crc32(data, self._crc)
        return data

    def _number(self, fmt, end):
        return struct.unpack(fmt, (yield from self._take(struct.calcsize(fmt), end)))[0]

    def _delta(self, end):
        start = self._offset
        value = 0
        for shift in (0, 7, 14):
            byte = yield from self._number('<B', end)
            value |= (byte & 127) << shift
            if byte < 128:
                require(shift == 0 or byte != 0, 'varint', start)
                delta = -(value // 2) - 1 if value & 1 else value // 2
                integer(delta, -65535, 65535, start)
                return delta
        raise SPBError('varint', start)

    def _record(self, parent, maximum):
        start = self._offset
        length = yield from self._number('<H', parent)
        end = self._offset + length
        require(end <= parent, 'record-boundary', parent)
        integer(length, 0, maximum, start)
        return start, end, length

    def _parse(self):
        magic = yield from self._take(4)
        require(magic == b'SPB1', 'magic', 0)
        w, p, e, n, length, reserved = struct.unpack('<HHIIII', (yield from self._take(20)))
        counts(w, p, e, n, (4, 6, 8, 12))
        integer(length, 8 * e, 1 << 20, 16)
        require(reserved == 0, 'reserved', 20)
        body_end = 24 + length
        records_end = body_end - 8 * e
        waves, patches, events = [], [], []
        total = 0
        for _ in range(w):
            start, end, length = yield from self._record(records_end, 4 + 4 * 4095)
            at = self._offset
            count = yield from self._number('<H', end)
            integer(count, 2, min(4096, 65536 - total), at)
            integer(length, 0, 4 + 4 * (count - 1), start)
            total += count
            value = yield from self._number('<h', end)
            values = [value]
            old_delta, old_run = None, 0
            while len(values) < count:
                at = self._offset
                run = yield from self._number('<B', end)
                integer(run, 1, min(255, count - len(values)), at)
                at = self._offset
                delta = yield from self._delta(end)
                require(delta != old_delta or old_run == 255, 'run-canonical', at)
                integer(value + run * delta, -32768, 32767, at)
                values.extend(value + j * delta for j in range(1, run + 1))
                value, old_delta, old_run = values[-1], delta, run
            require(self._offset == end, 'record-extra', self._offset)
            waves.append(Wave(tuple(values)))
        for _ in range(p):
            _, end, _ = yield from self._record(records_end, 170)
            at = self._offset
            wave, step, segments, release, initial = struct.unpack('<HIBBH', (yield from self._take(10, end)))
            require(wave < w, 'reference', at)
            table = waves[wave]
            integer(step, 1, 256 * len(table.samples) - 1, at + 2)
            integer(segments, 1, 32, at + 6)
            integer(release, 1, 255, at + 7)
            integer(initial, 0, 256, at + 8)
            require(self._offset + 3 * segments <= end, 'record-boundary', end)
            envelope = []
            duration = total = 0
            for _ in range(segments):
                at = self._offset
                duration += yield from self._delta(end)
                integer(duration, 1, min(65535, (1 << 20) - total), at)
                total += duration
                at = self._offset
                target = yield from self._number('<H', end)
                integer(target, 0, 256, at)
                envelope.append((duration, target))
            require(self._offset == end, 'record-extra', self._offset)
            patches.append(Patch(table, step, initial, release, tuple(envelope)))
        require(self._offset == records_end, 'body-extra', self._offset)
        held, previous = set(), 0
        for _ in range(e):
            at = self._offset
            event = struct.unpack('<IHH', (yield from self._take(8, body_end)))
            event_check(*event, n, p, previous, held, (at, at + 4, at + 6))
            previous = event[0]
            events.append(event)
        expected = struct.unpack('<I', (yield from self._take(4, checksum=False)))[0]
        require(expected == self._crc, 'checksum', body_end)
        return Bank(n, tuple(waves), tuple(patches), tuple(events))


def decode_stream(source, sizes=(BLOCK,)):
    from itertools import cycle

    decoder = Decoder()
    for size in cycle(sizes):
        integer(size, 1, BLOCK)
        chunk = source.read(size)
        require(isinstance(chunk, bytes) and len(chunk) <= size, 'read-progress')
        if not chunk:
            return decoder.finish()
        decoder.feed(chunk)
    raise SPBError('read-size')
