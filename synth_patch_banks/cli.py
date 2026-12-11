import argparse
import errno
import fcntl
import hashlib
import json
import os
import select
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .codec import decode_stream, encode, write_all
from .model import SPBError, require
from .render import Renderer
from .text import read_text, write_text

PREFIX = '.spb1-'


class Stdin:
    def __init__(self, fd):
        self.fd = fd
        self.deadline = time.monotonic() + 30

    def read(self, size):
        remaining = self.deadline - time.monotonic()
        require(remaining > 0 and select.select([self.fd], [], [], remaining)[0], 'input-timeout')
        return os.read(self.fd, size)


@contextmanager
def input_source(path):
    if path == '-':
        fd = sys.stdin.fileno()
        yield Stdin(fd), os.fstat(fd)
        return
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb', buffering=0) as source:
        identity = os.fstat(fd)
        require(stat.S_ISREG(identity.st_mode), 'input-type')
        yield source, identity


def metadata(name, directory):
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


def owned_file(info):
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600)


@contextmanager
def atomic_output(path, source_info, after_write=None):
    target = Path(path)
    require(target.name and not target.name.startswith(PREFIX), 'target-name')
    key = PREFIX + hashlib.sha256(os.fsencode(target.name)).hexdigest()
    lock_name, temporary = key + '.lock', key + '.part'
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        lock = os.open(lock_name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=directory)
        try:
            require(owned_file(os.fstat(lock)), 'lock-type')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise SPBError('target-busy') from exc
                raise
            existing = metadata(target.name, directory)
            if existing is not None:
                require(stat.S_ISREG(existing.st_mode), 'target-type')
                require((existing.st_dev, existing.st_ino) != (source_info.st_dev, source_info.st_ino),
                        'same-input-output')
            stale = metadata(temporary, directory)
            if stale is not None:
                require(owned_file(stale), 'staging-type')
                require((stale.st_dev, stale.st_ino) != (source_info.st_dev, source_info.st_ino),
                        'same-input-output')
                os.unlink(temporary, dir_fd=directory)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            replaced = False
            try:
                with os.fdopen(fd, 'wb', buffering=0) as sink:
                    yield sink
                    if after_write is not None:
                        after_write(sink)
                    os.fsync(sink.fileno())
                os.replace(temporary, target.name, src_dir_fd=directory, dst_dir_fd=directory)
                replaced = True
                try:
                    os.fsync(directory)
                except OSError as exc:
                    raise SPBError('publication-unconfirmed') from exc
            finally:
                if not replaced:
                    os.unlink(temporary, dir_fd=directory)
        finally:
            os.close(lock)
    finally:
        os.close(directory)


def execute(action, source_path, target=None, chunk_sizes=(1024,), read_sizes=(65536,), after_write=None):
    require(action in ('encode', 'decode', 'verify', 'render'), 'command')
    if action == 'render':
        require(chunk_sizes and all(type(size) is int and 1 <= size <= 32768 for size in chunk_sizes),
                'chunk-size')
    with input_source(source_path) as (source, identity):
        bank = read_text(source) if action == 'encode' else decode_stream(source, read_sizes)
        report = {'waves': len(bank.waves), 'patches': len(bank.patches),
                  'events': len(bank.events), 'samples': bank.samples}
        if action == 'verify':
            return report
        with atomic_output(target, identity, after_write) as sink:
            if action == 'encode':
                encode(bank, sink)
            elif action == 'decode':
                write_text(bank, sink)
            else:
                from itertools import cycle

                digest = hashlib.sha256()
                renderer = Renderer(bank)
                for size in cycle(chunk_sizes):
                    data = renderer.render(size)
                    if not data:
                        break
                    write_all(sink, data)
                    digest.update(data)
                report['pcm_sha256'] = digest.hexdigest()
        return report


def main(argv=None, *, after_write=None):
    parser = argparse.ArgumentParser(prog='synth_patch_banks')
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('encode', 'decode', 'verify', 'render'):
        command = commands.add_parser(action)
        command.add_argument('source')
        if action != 'verify':
            command.add_argument('-o', required=True, dest='target')
        if action == 'render':
            command.add_argument('--chunk', type=int, choices=range(1, 32769), metavar='COUNT', default=1024)
    args = parser.parse_args(argv)
    try:
        result = execute(args.action, args.source, getattr(args, 'target', None),
                         (getattr(args, 'chunk', 1024),), after_write=after_write)
    except SPBError as exc:
        print(exc, file=sys.stderr)
        return 1
    except OSError as exc:
        print(f'io-error ({errno.errorcode.get(exc.errno, "UNKNOWN")})', file=sys.stderr)
        return 1
    print(json.dumps(result, separators=(',', ':')))
    return 0
