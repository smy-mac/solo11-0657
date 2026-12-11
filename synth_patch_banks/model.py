from dataclasses import dataclass


class SPBError(ValueError):
    def __init__(self, category, offset=None):
        self.category, self.offset = category, offset
        super().__init__(category if offset is None else f'{category} at byte {offset}')


def require(condition, category, offset=None):
    if not condition:
        raise SPBError(category, offset)


def integer(value, low, high, offset=None):
    require(type(value) is int and low <= value <= high, 'range', offset)


def counts(waves, patches, events, samples, offsets=(None,) * 4):
    for value, maximum, offset in zip((waves, patches, events, samples),
                                      (64, 128, 8192, 1 << 18), offsets):
        integer(value, 0, maximum, offset)
    require(8 * samples + events <= 1 << 21, 'work-limit', offsets[3])


@dataclass(frozen=True, slots=True, eq=False)
class Wave:
    samples: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Patch:
    wave: Wave
    step: int
    initial: int
    release: int
    segments: tuple[tuple[int, int], ...]


@dataclass(frozen=True, slots=True)
class Bank:
    samples: int
    waves: tuple[Wave, ...] = ()
    patches: tuple[Patch, ...] = ()
    events: tuple[tuple[int, int, int], ...] = ()


def event_check(tick, note, selector, samples, patches, previous, held,
                offsets=(None,) * 3):
    integer(tick, 0, samples - 1, offsets[0])
    require(tick >= previous, 'event-order', offsets[0])
    integer(note, 1, 65535, offsets[1])
    integer(selector, 0, 65535, offsets[2])
    if selector == 65535:
        require(note in held, 'note-state', offsets[1])
        held.remove(note)
    else:
        require(selector < patches, 'reference', offsets[2])
        require(note not in held, 'note-state', offsets[1])
        held.add(note)


def validate(bank):
    require(isinstance(bank, Bank), 'model')
    require(all(type(seq) is tuple for seq in (bank.waves, bank.patches, bank.events)), 'model')
    counts(len(bank.waves), len(bank.patches), len(bank.events), bank.samples)
    wave_ids = {}
    total = 0
    for i, wave in enumerate(bank.waves):
        require(isinstance(wave, Wave) and type(wave.samples) is tuple, 'model')
        require(wave not in wave_ids, 'wave-identity')
        wave_ids[wave] = i
        integer(len(wave.samples), 2, 4096)
        total += len(wave.samples)
        integer(total, 0, 65536)
        for value in wave.samples:
            integer(value, -32768, 32767)
    for patch in bank.patches:
        require(isinstance(patch, Patch) and isinstance(patch.wave, Wave), 'model')
        require(patch.wave in wave_ids, 'reference')
        integer(patch.step, 1, len(patch.wave.samples) * 256 - 1)
        integer(patch.initial, 0, 256)
        integer(patch.release, 1, 255)
        require(type(patch.segments) is tuple, 'model')
        integer(len(patch.segments), 1, 32)
        total = 0
        for segment in patch.segments:
            require(type(segment) is tuple and len(segment) == 2, 'model')
            duration, target = segment
            integer(duration, 1, 65535)
            integer(target, 0, 256)
            total += duration
            integer(total, 1, 1 << 20)
    previous, held = 0, set()
    for event in bank.events:
        require(type(event) is tuple and len(event) == 3, 'model')
        event_check(*event, bank.samples, len(bank.patches), previous, held)
        previous = event[0]
    return wave_ids
