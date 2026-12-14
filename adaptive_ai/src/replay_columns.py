"""Process-family RAM cache for validated, policy-independent replay columns."""
import hashlib
import json
import mmap
import os
import struct
import threading
import uuid

ENV = 'ADAPTIVE_AI_REPLAY_RAM'
SLOT = 768 * 1024
COUNT = 16
SIZE = SLOT * COUNT
HEADER = struct.Struct('<32sI32s')
COLUMNS = ('ids', 'ts', 'received_raw', 'available', 'state_codes', 'attributes_codes',
           'user_codes', 'source_codes', 'received_order', 'received_sorted')
_lock = threading.Lock()
_owner = None
_mapping = None
_verified = {}


def parent_environment():
    """Only RAM-backed handles, scoped to this supervisor's lifetime."""
    global _owner
    with _lock:
        if _owner is None:
            try:
                if os.name == 'nt':
                    name = 'hm-replay-' + uuid.uuid4().hex
                    _owner = (name, mmap.mmap(-1, SIZE, tagname=name))
                elif hasattr(os, 'memfd_create'):
                    fd = os.memfd_create('hm-replay')
                    try:
                        os.ftruncate(fd, SIZE)
                    except OSError:
                        os.close(fd)
                        raise
                    _owner = (str(fd), fd)
                else:
                    return {}
            except OSError:
                return {}
        return {ENV: _owner[0]}


def worker_mapping():
    global _mapping
    if _mapping is not None:
        return _mapping
    name = os.environ.get(ENV)
    if not name or os.environ.get('ADAPTIVE_AI_TRAINING_WORKER') != '1':
        return None
    try:
        if os.name == 'nt' and name.startswith('hm-replay-'):
            _mapping = mmap.mmap(-1, SIZE, tagname=name)
        elif name.isdecimal() and hasattr(os, 'memfd_create'):
            path = f'/proc/{os.getppid()}/fd/{int(name)}'
            with open(path, 'r+b', buffering=0) as f:
                if os.readlink(f'/proc/self/fd/{f.fileno()}') == '/memfd:hm-replay (deleted)':
                    _mapping = mmap.mmap(f.fileno(), SIZE)
    except (OSError, ValueError):
        return None
    return _mapping


def register(boundary, entity, seed, digest):
    token = boundary['history_window']['token']
    if token not in _verified:
        _verified.clear()
        _verified[token] = {}
    _verified[token][entity, seed] = digest


def key_for(boundary, entity, index):
    window = boundary['history_window']
    verified = _verified.get(window.get('token'), {})
    if not all((entity, seed) in verified for seed in (False, True)):
        return None
    key = ('columns-v1', boundary['token'], entity, window['start_ts'], boundary['end_ts'],
           index.cover_start, index.cover_end, index.seed_rows, verified[entity, False], verified[entity, True])
    return hashlib.sha256(repr(key).encode()).digest()


def save(mapping, key, timeline):
    if timeline.memory_bytes() > SLOT - 4096:
        return False
    strings = json.dumps(timeline._strings, ensure_ascii=False).encode()
    payload = (struct.pack('<II', len(timeline), len(strings)) + strings
               + b''.join(getattr(timeline, field).tobytes() for field in COLUMNS))
    if len(payload) > SLOT - HEADER.size:
        return False
    offset = (key[0] % COUNT) * SLOT
    start = offset + HEADER.size
    mapping[start:start + len(payload)] = payload
    mapping[offset:start] = HEADER.pack(key, len(payload), hashlib.sha256(key + payload).digest())
    return True


def load(mapping, key, timeline, budget):
    offset = (key[0] % COUNT) * SLOT
    start = offset + HEADER.size
    found, length, checksum = HEADER.unpack(mapping[offset:start])
    if found != key or not 8 <= length <= min(SLOT - HEADER.size, budget):
        return False
    # Copy a bounded slot before verifying it. Concurrent replacement can
    # cause a miss but cannot change a verified payload under the consumer.
    payload = mapping[start:start + length]
    if hashlib.sha256(key + payload).digest() != checksum:
        return False
    n, size = struct.unpack_from('<II', payload)
    pos = 8 + size
    timeline._strings = json.loads(payload[8:pos])
    timeline._string_bytes = sum(len(s.encode()) for s in timeline._strings if s)
    timeline._string_codes = {s: i for i, s in enumerate(timeline._strings)}
    for field in COLUMNS:
        values = getattr(timeline, field)
        end = pos + n * values.itemsize
        values.frombytes(payload[pos:end])
        pos = end
    return pos == length and timeline.memory_bytes() * 2 <= budget
