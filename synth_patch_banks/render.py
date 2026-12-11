import struct
from dataclasses import dataclass

from .model import Patch, integer, require, validate


@dataclass(slots=True)
class Voice:
    note: int
    patch: Patch
    start: int
    phase: int = 0
    segment: int = 0
    segment_start: int = 0
    gain_start: int = 0
    released: int | None = None
    release_gain: int = 0

    def natural_gain(self, tick):
        age = tick - self.start
        segments = self.patch.segments
        while self.segment < len(segments):
            duration, target = segments[self.segment]
            elapsed = age - self.segment_start
            if elapsed < duration:
                return self.gain_start + (target - self.gain_start) * elapsed // duration
            self.segment_start += duration
            self.gain_start = target
            self.segment += 1
        return self.gain_start

    def sample(self, tick):
        if self.released is None:
            gain = self.natural_gain(tick)
        else:
            length = self.patch.release
            gain = self.release_gain * (length - (tick - self.released)) // length
        table = self.patch.wave.samples
        i, fraction = divmod(self.phase, 256)
        wave = (table[i] * (256 - fraction) + table[(i + 1) % len(table)] * fraction) // 256
        self.phase = (self.phase + self.patch.step) % (256 * len(table))
        return wave * gain // 256


class Renderer:
    def __init__(self, bank):
        validate(bank)
        self._bank = bank
        self.reset()

    def reset(self):
        self._tick = self._event = 0
        self._failed = False
        self._slots = [None] * 8

    def _apply(self, tick, note, selector):
        slots = self._slots
        if selector == 65535:
            for voice in slots:
                if voice is not None and voice.note == note and voice.released is None:
                    voice.release_gain = voice.natural_gain(tick)
                    voice.released = tick
                    break
            return
        try:
            index = slots.index(None)
        except ValueError:
            index = min(range(8), key=lambda i: (slots[i].released is None,
                        slots[i].start if slots[i].released is None else slots[i].released, i))
        patch = self._bank.patches[selector]
        slots[index] = Voice(note, patch, tick, gain_start=patch.initial)

    def render(self, count):
        require(not self._failed, 'renderer-state')
        try:
            integer(count, 0, 32768)
        except ValueError:
            self._failed = True
            self._slots.clear()
            raise
        count = min(count, self._bank.samples - self._tick)
        output = bytearray(count * 2)
        events = self._bank.events
        for offset in range(count):
            tick = self._tick
            for index, voice in enumerate(self._slots):
                if voice is not None and voice.released is not None and tick - voice.released >= voice.patch.release:
                    self._slots[index] = None
            while self._event < len(events) and events[self._event][0] == tick:
                self._apply(*events[self._event])
                self._event += 1
            mixed = sum(voice.sample(tick) for voice in self._slots if voice is not None)
            struct.pack_into('<h', output, 2 * offset, max(-32768, min(32767, mixed)))
            self._tick += 1
        return bytes(output)
