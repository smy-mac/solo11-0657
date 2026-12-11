import json
import re

from .codec import BLOCK, write_all
from .model import Bank, Patch, SPBError, Wave, counts, event_check, integer, require, validate

TOKEN = re.compile(rb'[ \t\r]*(-?(?:0|[1-9][0-9]{0,9})(?![0-9])|"(?:samples|wave|patch|event)"|[\[\],])')
SPACE = re.compile(rb'[ \t\r]*')


def parse_line(line, base):
    """Parse the bounded JSON subset, keeping the location of every value."""
    try:
        line.decode('utf-8', 'strict')
    except UnicodeDecodeError as exc:
        raise SPBError('utf8', base + exc.start) from exc
    pos = tokens = 0

    def next_token():
        nonlocal pos, tokens
        match = TOKEN.match(line, pos)
        if match is None:
            raise SPBError('text-token', base + SPACE.match(line, pos).end())
        pos = match.end()
        tokens += 1
        at = base + match.start(1)
        require(tokens <= 10000, 'token-limit', at)
        return match[1], at

    def value(token, at, depth):
        if token == b'[':
            require(depth < 3, 'depth-limit', at)
            items = []
            token, location = next_token()
            if token != b']':
                while True:
                    items.append(value(token, location, depth + 1))
                    token, location = next_token()
                    if token == b']':
                        break
                    require(token == b',', 'text-syntax', location)
                    token, location = next_token()
            return items, at
        require(token not in (b']', b','), 'text-syntax', at)
        return (token[1:-1] if token.startswith(b'"') else int(token)), at

    result = value(*next_token(), 0)
    extra = SPACE.match(line, pos).end()
    require(extra == len(line), 'text-extra', base + extra)
    return result


def lines(source):
    pending = bytearray()
    offset = 0
    while True:
        data = source.read(BLOCK)
        require(isinstance(data, bytes) and len(data) <= BLOCK, 'read-progress')
        if not data:
            require(not pending, 'truncated', offset + len(pending))
            return
        start = 0
        while start < len(data):
            next_lf = data.find(b'\n', start)
            complete = next_lf != -1
            stop = next_lf + 1 if complete else len(data)
            size = len(pending) + stop - start
            limit = min(BLOCK, (2 << 20) - offset)
            require(size <= limit, 'text-limit' if limit < BLOCK else 'line-limit', offset + limit)
            pending.extend(data[start:stop])
            if complete:
                yield pending[:-1], offset
                offset += size
                pending.clear()
            start = stop


def array(node, length=None):
    value, at = node
    require(type(value) is list, 'text-array', at)
    if length is not None:
        require(len(value) == length, 'text-arity', value[length][1] if len(value) > length else at)
    return value


def number(node, low, high):
    value, at = node
    integer(value, low, high, at)
    return value


def read_text(source):
    order = {b'samples': 0, b'wave': 1, b'patch': 2, b'event': 3}
    waves, patches, events = [], [], []
    phase, total, previous, held = -1, 0, 0, set()
    samples = 0
    for line, base in lines(source):
        fields = array(parse_line(line, base))
        require(fields, 'text-tag', base)
        tag, at = fields[0]
        require(type(tag) is bytes and tag in order, 'text-tag', at)
        stage = order[tag]
        require((phase == -1 and stage == 0) or (stage > 0 and phase >= 0 and stage >= phase),
                'text-order', at)
        phase = stage
        arity = (2, 2, 6, 4)[stage]
        array((fields, base), arity)
        if stage == 0:
            samples = number(fields[1], 0, 1 << 18)
        elif stage == 1:
            require(len(waves) < 64, 'range', at)
            values = array(fields[1])
            integer(len(values), 2, min(4096, 65536 - total), fields[1][1])
            total += len(values)
            waves.append(Wave(tuple(number(node, -32768, 32767) for node in values)))
        elif stage == 2:
            require(len(patches) < 128, 'range', at)
            reference, pos = fields[1]
            require(type(reference) is int and 0 <= reference < len(waves), 'reference', pos)
            wave = waves[reference]
            step = number(fields[2], 1, 256 * len(wave.samples) - 1)
            initial = number(fields[3], 0, 256)
            release = number(fields[4], 1, 255)
            segments = array(fields[5])
            integer(len(segments), 1, 32, fields[5][1])
            envelope = []
            duration_total = 0
            for segment in segments:
                duration, target = array(segment, 2)
                length = number(duration, 1, min(65535, (1 << 20) - duration_total))
                duration_total += length
                envelope.append((length, number(target, 0, 256)))
            patches.append(Patch(wave, step, initial, release, tuple(envelope)))
        else:
            require(len(events) < 8192, 'range', at)
            require(8 * samples + len(events) + 1 <= 1 << 21, 'work-limit', at)
            event = tuple(node[0] for node in fields[1:])
            event_check(*event, samples, len(patches), previous, held, tuple(node[1] for node in fields[1:]))
            previous = event[0]
            events.append(event)
    require(phase >= 0, 'truncated', 0)
    counts(len(waves), len(patches), len(events), samples)
    return Bank(samples, tuple(waves), tuple(patches), tuple(events))


def write_text(bank, sink):
    ids = validate(bank)

    def rows():
        yield 'samples', bank.samples
        for wave in bank.waves:
            yield 'wave', wave.samples
        for patch in bank.patches:
            yield 'patch', ids[patch.wave], patch.step, patch.initial, patch.release, patch.segments
        for event in bank.events:
            yield 'event', *event

    for row in rows():
        write_all(sink, (json.dumps(row, separators=(',', ':')) + '\n').encode('ascii'))
