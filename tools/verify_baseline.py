#!/usr/bin/env python3
"""Run the offline SPB1 verification and emit a systems-baseline-v1 report."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import py_compile
import random
import select
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
COMMAND = ['python3', '-B', 'tools/verify_baseline.py']
SEED = 31847
WORKERS, PACKS, SAMPLES = 2, 4, 16384
CHUNKS, READS = (1, 127, 1024), (7, 511, 4096, 13)
PYTHON = sys.executable or shutil.which('python3') or '/proc/self/exe'
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import synth_patch_banks
from synth_patch_banks.cli import execute
from oracle import interpret, synthesize
from test_spb import text_bytes


def insist(condition, message):
    if not condition:
        raise RuntimeError(message)


def inputs():
    rng = random.Random(SEED)
    for packet in range(WORKERS * PACKS):
        waves = [[10000 - packet] * 512, [-30000 + 110 * i for i in range(512)],
                 [30000 - 110 * i for i in range(512)],
                 [rng.randint(-32768, 32767) for _ in range(512)]]
        rows = [['samples', SAMPLES], *[['wave', wave] for wave in waves]]
        for i in range(16):
            rows.append(['patch', i % 4, rng.randrange(1, 512 * 256), rng.randrange(257),
                         (13, 64, 141, 255)[(i + i // 4) % 4],
                         [[rng.randrange(1, 257), rng.randrange(257)] for _ in range(3)]])
        for batch, tick in enumerate(range(0, SAMPLES, 1024)):
            rows.extend(['event', tick, note, (packet + batch + note) % 16] for note in range(1, 11))
            rows.extend(['event', tick + 384, note, 65535] for note in range(1, 11))
        yield rows


def worker(directory, gate, ready):
    os.write(ready, b'R')
    os.close(ready)
    # Closing the single controller writer broadcasts EOF to every worker.
    insist(os.read(gate, 1) == b'', 'invalid start gate')
    os.close(gate)
    start = time.monotonic_ns()
    results = []
    for index in range(PACKS):
        stem = directory / str(index)
        bank, pcm = stem.with_suffix('.spb'), stem.with_suffix('.pcm')
        execute('encode', str(stem.with_suffix('.jsonl')), str(bank))
        results.append(execute('render', str(bank), str(pcm), CHUNKS, READS))
    finish = time.monotonic_ns()
    print(json.dumps({'start_ns': start, 'finish_ns': finish, 'packets': results}), flush=True)


def run_round(directory, payloads, expected, deadline, entry):
    directory.mkdir()
    folders = []
    for index in range(WORKERS):
        folder = directory / str(index)
        folder.mkdir()
        folders.append(folder)
        for packet in range(PACKS):
            (folder / f'{packet}.jsonl').write_bytes(payloads[index * PACKS + packet])
    deadline = min(deadline, time.monotonic() + 90)
    pids = {}
    gate_read, gate_write = os.pipe()
    ready_read, ready_write = os.pipe()
    try:
        for folder in folders:
            pid = os.fork()
            if pid == 0:
                code = 1
                try:
                    os.close(gate_write)
                    os.close(ready_read)
                    for index, name in ((1, 'stdout'), (2, 'stderr')):
                        with (folder / name).open('wb') as log:
                            os.dup2(log.fileno(), index)
                    worker(folder, gate_read, ready_write)
                    code = 0
                except BaseException:
                    traceback.print_exc()
                finally:
                    sys.stdout.flush()
                    sys.stderr.flush()
                    os._exit(code)
            pids[pid] = folder
        ready = b''
        while len(ready) < WORKERS:
            timeout = max(0, deadline - time.monotonic())
            insist(timeout > 0 and select.select([ready_read], [], [], timeout)[0], 'worker gate timeout')
            token = os.read(ready_read, WORKERS - len(ready))
            insist(token and set(token) == {ord('R')}, 'worker gate failed')
            ready += token
        released = time.monotonic_ns()
        os.close(gate_write)
        gate_write = None
        while pids:
            insist(time.monotonic() < deadline, 'worker round timeout')
            for pid, folder in list(pids.items()):
                done, status, usage = os.wait4(pid, os.WNOHANG)
                if not done:
                    continue
                del pids[pid]
                rss = usage.ru_maxrss / 1024 if sys.platform == 'darwin' else usage.ru_maxrss
                record = {'pid': pid, 'exit': os.waitstatus_to_exitcode(status), 'rss_kib': rss,
                          'stdout': (folder / 'stdout').read_text(), 'stderr': (folder / 'stderr').read_text(),
                          'worker': int(folder.name)}
                entry['workers'].append(record)
                insist(record['exit'] == 0 and rss > 0, 'worker process failed')
                record.update(json.loads(record['stdout']))
            if pids:
                time.sleep(0.005)
    finally:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for pid, folder in pids.items():
            _, status, _ = os.wait4(pid, 0)
            entry['workers'].append({'pid': pid, 'exit': os.waitstatus_to_exitcode(status),
                                     **{name: (folder / name).read_text() if (folder / name).exists() else ''
                                        for name in ('stdout', 'stderr')}})
        for fd in (gate_read, gate_write, ready_read, ready_write):
            if fd is not None:
                os.close(fd)
    records = entry['workers']
    overlap = min(record['finish_ns'] for record in records) - max(record['start_ns'] for record in records)
    insist(overlap > 0, 'worker production intervals did not overlap')
    seconds = (max(record['finish_ns'] for record in records) - released) / 1e9
    entry.update(seconds=seconds, overlap_ns=overlap, released_ns=released,
                 samples_per_second=WORKERS * PACKS * SAMPLES / seconds)
    for record in records:
        worker_index = record['worker']
        for packet, summary in enumerate(record['packets']):
            bank = (folders[worker_index] / f'{packet}.spb').read_bytes()
            pcm = (folders[worker_index] / f'{packet}.pcm').read_bytes()
            rows, reference = expected[worker_index * PACKS + packet]
            insist(interpret(bank) == rows, 'decoded model differs from independent reference')
            insist(pcm == reference, 'published PCM differs from independent reference')
            insist(summary == {'waves': 4, 'patches': 16, 'events': 320, 'samples': SAMPLES,
                               'pcm_sha256': hashlib.sha256(reference).hexdigest()}, 'incorrect summary')


def platform_data():
    limits = {}
    for key, filename in (('cpu', 'cpu.max'), ('memory_bytes', 'memory.max'), ('pids', 'pids.max')):
        try:
            limits[key] = (Path('/sys/fs/cgroup') / filename).read_text().strip()
        except OSError:
            limits[key] = 'unknown'
    return {'machine': platform.node() or 'unknown', 'architecture': platform.machine() or 'unknown',
            'execution_platform': platform.platform(), 'host_platform': 'unknown',
            'python': platform.python_version(), 'image_id': 'unknown', 'limits_cgroup_v2': limits,
            'module_path': str(Path(synth_patch_banks.__file__).resolve()),
            'network_isolation': 'unknown', 'network_used': False}


def run_tests(report, directory, deadline):
    command = [PYTHON, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-v']
    evidence = report['test_run'] = {'command': command}
    with (directory / 'tests.stdout').open('w+b') as stdout, (directory / 'tests.stderr').open('w+b') as stderr:
        with subprocess.Popen(command, cwd=ROOT, stdout=stdout, stderr=stderr, start_new_session=True) as tests:
            try:
                tests.wait(timeout=max(0, deadline - time.monotonic()))
            finally:
                if tests.poll() is None:
                    os.killpg(tests.pid, signal.SIGKILL)
                    tests.wait(timeout=5)
                stdout.seek(0)
                stderr.seek(0)
                evidence.update(exit=tests.returncode, stdout=stdout.read().decode(), stderr=stderr.read().decode())
    insist(evidence['exit'] == 0, 'complete test suite failed')


def verify(report, directory, deadline):
    insist(__debug__, 'baseline requires enabled assertions')
    insist(sys.platform in ('linux', 'darwin'), 'unknown wait4 RSS units')
    insist(Path(synth_patch_banks.__file__).resolve().parent == ROOT / 'synth_patch_banks',
           'import did not resolve to the source tree')
    files = sorted([*(ROOT / 'synth_patch_banks').glob('*.py'), *(ROOT / 'tests').glob('*.py'), Path(__file__)])
    for index, path in enumerate(files):
        py_compile.compile(str(path), cfile=str(directory / f'{index}.pyc'), doraise=True)
    report['compiled_sources'] = [str(path.resolve().relative_to(ROOT)) for path in files]
    report['source_sha256'] = {str(path.resolve().relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                               for path in [*files, ROOT / 'README.md']}
    run_tests(report, directory, deadline)
    report['checks'].extend({'name': name, 'passed': True} for name in (
        'full offline suite and golden output', 'adversarial bounds, EOF, CRC and session reset',
        'staged CLI SIGKILL preserves old or absent target; contention and restart verified'))
    rows = list(inputs())
    payloads = [text_bytes(packet) for packet in rows]
    report['workload']['input_sha256'] = [hashlib.sha256(data).hexdigest() for data in payloads]
    expected = [(packet, synthesize(packet)) for packet in rows]
    for i in range(4):
        round_report = {'warmup': i == 0, 'workers': []}
        report['rounds'].append(round_report)
        run_round(directory / f'round-{i}', payloads, expected, deadline, round_report)
    report['checks'].append({'name': 'overlapping worker production paths match independent model and PCM', 'passed': True})
    measured = report['rounds'][1:]
    report['measurements'] = [
        {'name': 'throughput', 'value': statistics.median(r['samples_per_second'] for r in measured), 'unit': 'samples/s'},
        {'name': 'peak_rss', 'value': max(p['rss_kib'] for r in measured for p in r['workers']), 'unit': 'KiB'},
    ]


def deadline_expired(*_):
    raise TimeoutError('overall baseline deadline exceeded')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--report-dir', type=Path)
    args = parser.parse_args()
    report = {'kind': 'systems-baseline-v1', 'command': COMMAND, 'environment': platform_data(),
              'workload': {'records': WORKERS * PACKS, 'concurrency': WORKERS, 'warmup': 1,
                           'repetitions': 3, 'seed': SEED, 'samples_per_record': SAMPLES,
                           'waves_per_record': 4, 'samples_per_wave': 512, 'patches_per_record': 16,
                           'segments_per_patch': 3, 'events_per_record': 320, 'render_chunks': CHUNKS,
                           'input_chunks': READS}, 'checks': [], 'measurements': [], 'rounds': [],
              'rss_method': 'maximum per-PID lifetime ru_maxrss from wait4 across six measured workers; Linux KiB, Darwin bytes divided by 1024'}
    deadline = time.monotonic() + 600
    previous = signal.signal(signal.SIGALRM, deadline_expired)
    signal.alarm(600)
    try:
        with tempfile.TemporaryDirectory(prefix='spb-baseline-') as tmp:
            verify(report, Path(tmp), deadline)
        report['exit'] = 0
    except Exception:
        report['exit'] = 1
        report['failure'] = traceback.format_exc()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    line = json.dumps(report, ensure_ascii=True, allow_nan=False)
    if args.report_dir:
        args.report_dir.mkdir(parents=True, exist_ok=True)
        raw = (line + '\n').encode()
        (args.report_dir / 'report.json').write_bytes(raw)
        (args.report_dir / 'report.sha256').write_text(hashlib.sha256(raw).hexdigest() + '\n')
        for stream in ('stdout', 'stderr'):
            (args.report_dir / f'tests.{stream}').write_text(report.get('test_run', {}).get(stream, ''))
    print(line)
    return report['exit']


if __name__ == '__main__':
    raise SystemExit(main())
