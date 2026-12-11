import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import select
import signal
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

from oracle import GOLDEN, PCM, interpret, synthesize
from synth_patch_banks import Decoder, Renderer, SPBError, encode
from synth_patch_banks.text import read_text

INTERPRETER = sys.executable or shutil.which("python3") or "/proc/self/exe"
CLI = [INTERPRETER, '-B', '-m', 'synth_patch_banks']


def text_bytes(rows):
    return b''.join((json.dumps(row, separators=(',', ':')) + '\n').encode() for row in rows)


def bank_of(data):
    decoder = Decoder()
    decoder.feed(data)
    return decoder.finish()


def encoded(bank):
    sink = io.BytesIO()
    encode(bank, sink)
    return sink.getvalue()


def corrected(data):
    return data[:-4] + struct.pack('<I', zlib.crc32(data[:-4]))


def edit(offset, replacement):
    return corrected(GOLDEN[:offset] + replacement + GOLDEN[offset + len(replacement):])


class CodecTests(unittest.TestCase):
    def test_golden_and_all_cuts(self):
        self.assertEqual(len(GOLDEN), 87)
        self.assertEqual(GOLDEN[83:], bytes.fromhex('9352da0c'))
        self.assertEqual(synthesize(interpret(GOLDEN)), PCM)
        for cut in range(len(GOLDEN) + 1):
            decoder = Decoder()
            decoder.feed(GOLDEN[:cut])
            decoder.feed(GOLDEN[cut:])
            bank = decoder.finish()
            self.assertIs(bank.patches[0].wave, bank.patches[1].wave)
            self.assertEqual(encoded(bank), GOLDEN)
            self.assertEqual(Renderer(bank).render(8), PCM)
            with self.assertRaisesRegex(SPBError, 'decoder-state'):
                decoder.finish()
        decoder = Decoder()
        for byte in GOLDEN:
            decoder.feed(bytes([byte]))
        self.assertEqual(encoded(decoder.finish()), GOLDEN)

    def test_truncation_and_reset(self):
        decoder = Decoder()
        for size in range(len(GOLDEN)):
            decoder.feed(GOLDEN[:size])
            with self.assertRaisesRegex(SPBError, f'^truncated at byte {size}$'):
                decoder.finish()
            with self.assertRaisesRegex(SPBError, 'decoder-state'):
                decoder.feed(GOLDEN)
            decoder.reset()
        decoder.feed(GOLDEN)
        self.assertEqual(encoded(decoder.finish()), GOLDEN)

    def test_malformed(self):
        bad = [
            (b'BAD!' + GOLDEN[4:], 'magic', 0),
            (GOLDEN[:-1] + b'X', 'checksum', 83),
            (GOLDEN + b'X', 'trailing-data', 87),
            (edit(12, struct.pack('<I', 1 << 18)), 'work-limit', 12),
            (edit(16, struct.pack('<I', (1 << 20) + 1)), 'range', 16),
            (edit(4, b'\x41'), 'range', 4),
            (edit(24, b'\xff'), 'record-boundary', 67),
            (edit(24, b'\x05'), 'record-boundary', 31),
            (edit(30, b'\x04'), 'range', 30),
            (edit(28, b'\xff\x7f'), 'range', 33),
            (edit(31, b'\x80\x00'), 'varint', 31),
            (edit(31, b'\x80\x80\x80'), 'varint', 31),
            (edit(39, b'\x01'), 'reference', 39),
            (edit(45, b'\x00'), 'range', 45),
            (edit(49, b'\x00'), 'range', 49),
            (edit(73, b'\x02'), 'reference', 73),
            (edit(79, b'\x06'), 'note-state', 79),
            (edit(67, b'\x05'), 'event-order', 75),
            (edit(75, b'\x08'), 'range', 75),
        ]
        for data, category, offset in bad:
            for width in (1, 7, 65536):
                with self.subTest(category=category, offset=offset, width=width):
                    decoder = Decoder()
                    with self.assertRaisesRegex(SPBError, f'^{category} at byte {offset}$'):
                        for i in range(0, len(data), width):
                            decoder.feed(data[i:i + width])
                        decoder.finish()
                    with self.assertRaisesRegex(SPBError, 'decoder-state'):
                        decoder.finish()

    def test_text_bounds_and_short_io(self):
        class Short(io.BytesIO):
            def read(self, size):
                return super().read(min(size, 3))

            def write(self, data):
                return super().write(data[:2])

        golden_text = text_bytes(interpret(GOLDEN))
        bank = read_text(Short(golden_text))
        sink = Short()
        encode(bank, sink)
        self.assertEqual(sink.getvalue(), GOLDEN)
        for invalid, category in [(b'[[[[0]]]]\n', 'depth-limit'), (b'["samples",true]\n', 'text-token'),
                                  (b'["samples",10000000000]\n', 'text-token'),
                                  (golden_text[:-1], 'truncated'), (b'\xef\xbb\xbf' + golden_text, 'text-token'),
                                  (b'["samples",0]\n\n', 'text-token'), (b' ' * 65536 + b'\n', 'line-limit')]:
            for stream in (io.BytesIO, Short):
                with self.assertRaisesRegex(SPBError, category):
                    read_text(stream(invalid))
        class Stalled:
            def write(self, data):
                return 0
        with self.assertRaisesRegex(SPBError, 'write-progress'):
            encode(bank, Stalled())

    def test_runs_and_integer_render(self):
        waves = [[2000] * 257, list(range(255, -1, -1)), [-32768, -1, 32767, -32768],
                 [32767, 32767], [-32768, -32768]]
        events = [[0, n, 3] for n in range(1, 11)]
        events += [[3, n, 65535] for n in range(1, 11)]
        events += [[3, n, 4] for n in range(1, 9)]
        events += [[4, 1, 65535], [4, 2, 65535], [4, 10, 2], [4, 1, 1], [5, 2, 0]]
        rows = [['samples', 25], *[['wave', w] for w in waves],
                *[['patch', i, 321, 256, 5, [[2, 255], [5, 256]]] for i in range(5)],
                *[['event', *event] for event in events]]
        bank = read_text(io.BytesIO(text_bytes(rows)))
        data = encoded(bank)
        self.assertEqual(data[30:34], bytes([255, 0, 1, 0]))
        self.assertEqual(interpret(data), rows)
        expected = synthesize(rows)
        self.assertIn(b'\xff\x7f', expected)
        self.assertIn(b'\x00\x80', expected)
        for plan in ([25], [1] * 25, [3, 1, 1, 20], [0, 2, 3, 7, 20]):
            a, b = Renderer(bank_of(data)), Renderer(bank)
            self.assertEqual(b''.join(a.render(n) for n in plan), expected)
            self.assertEqual(a.render(1), b'')
            self.assertEqual(b.render(25), expected)
            with self.assertRaises(SPBError):
                a.render(32769)
            with self.assertRaisesRegex(SPBError, 'renderer-state'):
                a.render(1)
            a.reset()
            self.assertEqual(a.render(25), expected)
        empty = read_text(io.BytesIO(b'["samples",0]\n'))
        self.assertEqual(Renderer(bank_of(encoded(empty))).render(2), b'')


class PublicationTests(unittest.TestCase):
    def run_cli(self, args, **kwargs):
        result = subprocess.run(CLI + args, capture_output=True, timeout=10, **kwargs)
        print(f'cli {args[0]} exit={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}', flush=True)
        return result

    def test_real_pipe_and_failure_retains_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'pcm'
            with tempfile.TemporaryFile() as stderr:
                with subprocess.Popen(CLI + ['render', '-', '-o', str(target), '--chunk', '1'],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                                      bufsize=0) as child:
                    try:
                        for byte in GOLDEN:
                            self.assertEqual(child.stdin.write(bytes([byte])), 1)
                        child.stdin.close()
                        self.assertEqual(child.wait(timeout=10), 0)
                        stdout = child.stdout.read()
                        stderr.seek(0)
                        print(f'pipe render exit={child.returncode} stdout={stdout!r} stderr={stderr.read()!r}', flush=True)
                        result = json.loads(stdout)
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.wait(timeout=5)
            self.assertEqual(result['pcm_sha256'], hashlib.sha256(PCM).hexdigest())
            self.assertEqual(target.read_bytes(), PCM)
            for bad in (GOLDEN[:-1], b'BAD!' + GOLDEN[4:], edit(24, b'\xff')):
                result = self.run_cli(['render', '-', '-o', str(target)], input=bad)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(target.read_bytes(), PCM)

    def test_stdin_deadline_with_open_writer(self):
        from unittest.mock import patch
        from synth_patch_banks.cli import Stdin

        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, b'SPB1')
            stream = Stdin(read_fd)
            self.assertEqual(stream.read(65536), b'SPB1')
            # The pipe writer remains open, so an ordinary blocking read would wait indefinitely.
            with patch('synth_patch_banks.cli.time.monotonic', return_value=stream.deadline - 0.01):
                with self.assertRaisesRegex(SPBError, 'input-timeout'):
                    stream.read(65536)
        finally:
            os.close(write_fd)
            os.close(read_fd)

    def test_kill_staged_and_recover_each_output(self):
        hook = '''import os, sys, select
from synth_patch_banks.cli import main
def gate(sink):
    assert os.fstat(sink.fileno()).st_size > 0
    os.write(1, b'staged\\n')
    select.select([0], [], [], 15)
    raise RuntimeError('test gate exited before receiving SIGKILL')
raise SystemExit(main(sys.argv[1:], after_write=gate))
'''
        for action, input_data, output in [('encode', text_bytes(interpret(GOLDEN)), GOLDEN),
                                           ('decode', GOLDEN, text_bytes(interpret(GOLDEN))),
                                           ('render', GOLDEN, PCM)]:
            for existing in (False, True):
                with self.subTest(action=action, existing=existing), tempfile.TemporaryDirectory() as tmp:
                    source, target = Path(tmp) / 'input', Path(tmp) / 'output'
                    source.write_bytes(input_data)
                    if existing:
                        target.write_bytes(b'prior')
                    args = [action, str(source), '-o', str(target)]
                    with subprocess.Popen([INTERPRETER, '-B', '-c', hook, *args],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE) as child:
                        try:
                            self.assertTrue(select.select([child.stdout], [], [], 10)[0])
                            self.assertEqual(child.stdout.readline(), b'staged\n')
                            staged, = Path(tmp).glob('*.part')
                            self.assertEqual(staged.read_bytes(), output)
                            busy = self.run_cli(args)
                            self.assertNotEqual(busy.returncode, 0)
                            self.assertIn(b'target-busy', busy.stderr)
                        finally:
                            if child.poll() is None:
                                os.kill(child.pid, signal.SIGKILL)
                            out, err = child.communicate(timeout=5)
                            print(f'{action} staged pid={child.pid} exit={child.returncode} stdout={out!r} stderr={err!r}', flush=True)
                    self.assertEqual(child.returncode, -signal.SIGKILL)
                    self.assertEqual(target.read_bytes() if target.exists() else None, b'prior' if existing else None)
                    self.assertTrue(staged.exists())
                    result = self.run_cli(args)
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(target.read_bytes(), output)
                    self.assertFalse(staged.exists())

    def test_target_types_and_late_sync_error(self):
        from unittest.mock import patch
        from synth_patch_banks.cli import execute

        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / 'source', Path(tmp) / 'target'
            source.write_bytes(GOLDEN)
            target.symlink_to(source)
            with self.assertRaisesRegex(SPBError, 'target-type'):
                execute('render', str(source), str(target))
            target.unlink()
            os.link(source, target)
            with self.assertRaisesRegex(SPBError, 'same-input-output'):
                execute('render', str(source), str(target))
            target.unlink()
            target.mkdir()
            with self.assertRaisesRegex(SPBError, 'target-type'):
                execute('render', str(source), str(target))
            target.rmdir()
            with patch('synth_patch_banks.cli.os.fsync', side_effect=[None, OSError('directory sync')]):
                with self.assertRaisesRegex(SPBError, 'publication-unconfirmed'):
                    execute('render', str(source), str(target))
            self.assertEqual(target.read_bytes(), PCM)
