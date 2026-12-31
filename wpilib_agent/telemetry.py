"""Read-only NT4 observation and bounded, self-contained capture evidence.

Receive times are host monotonic times, never robot-cycle timestamps. Native NT
queue overflow is not measurable; a full drain is evidence of *possible* loss.
"""
from __future__ import annotations

import asyncio
import base64
from collections import deque
import fnmatch
import hashlib
import json
import math
from pathlib import Path
import time
import os
import stat
import threading
from uuid import uuid4

from . import native
from .logs import CHASSIS_SCHEMA, Decoder
from .workspace import OperationError

MAX_CAPTURE_BYTES = 32 * 1024 * 1024
MAX_VALUE_BYTES = 1024 * 1024

MAX_CAPTURE_RECORD_BYTES = 2 * MAX_VALUE_BYTES
# Small payloads stay in their own row. One synced file, manifest rewrite and
# quota scan per struct sample cannot keep up with a 50 Hz robot loop.
INLINE_RAW_BYTES = 1024
WRITER_QUEUE_ITEMS = 64
WRITER_QUEUE_BYTES = 8 * 1024 * 1024
WRITER_PREVIEW_BYTES = 256 * 1024
CAPTURE_FOOTER_RESERVE_BYTES = 4096
WRITER_FINALIZE_SECONDS = 10.0


class _BoundedCaptureQueue:
    """Bounded FIFO admission with byte accounting that includes in-flight work."""

    def __init__(self, *, max_items=WRITER_QUEUE_ITEMS, max_bytes=WRITER_QUEUE_BYTES):
        self._condition = threading.Condition()
        self._items = deque()
        self._outstanding_bytes = 0
        self._outstanding_items = 0
        self._max_items = max_items
        self._max_bytes = max_bytes
        self._closed = False
        self._summary = None
        self._failure = None
        self._deadline = None

    def put(self, item, size):
        if type(size) is not int or size < 0:
            raise ValueError("Invalid capture queue item size")
        with self._condition:
            if self._closed or self._failure is not None:
                return False
            if self._outstanding_items >= self._max_items:
                return False
            if self._outstanding_bytes + size > self._max_bytes:
                return False
            self._items.append((item, size))
            self._outstanding_bytes += size
            self._outstanding_items += 1
            self._condition.notify()
            return True

    def get(self):
        with self._condition:
            while not self._items and not self._closed:
                self._condition.wait()
            if not self._items:
                return None
            item, size = self._items.popleft()
            # Keep the item's bytes charged until the writer commits it.
            return item, size

    def complete(self, size):
        with self._condition:
            self._outstanding_bytes = max(0, self._outstanding_bytes - size)
            self._outstanding_items = max(0, self._outstanding_items - 1)
            self._condition.notify()

    def close(self, summary, deadline=None):
        with self._condition:
            if not self._closed:
                self._closed = True
                self._summary = summary
                self._deadline = deadline
            self._condition.notify()

    def abort(self, failure):
        with self._condition:
            if self._failure is None:
                self._failure = failure
            self._closed = True
            self._items.clear()
            self._outstanding_bytes = 0
            self._outstanding_items = 0
            self._condition.notify()

    def discard_pending(self):
        with self._condition:
            count = len(self._items)
            self._items.clear()
            self._outstanding_bytes = 0
            self._outstanding_items = 0
            self._condition.notify_all()
            return count

    @property
    def deadline(self):
        with self._condition:
            return self._deadline

    @property
    def summary(self):
        with self._condition:
            return self._summary

    @property
    def failure(self):
        with self._condition:
            return self._failure


class _CaptureWriter:
    """Own capture persistence on one FIFO writer thread."""

    def __init__(self, run, relative, capture_id, topics, origin_ns):
        self.run = run
        self.relative = relative
        self.capture_id = capture_id
        self.topics = topics
        self.origin_ns = origin_ns
        self._queue = _BoundedCaptureQueue()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="wpilib-agent-capture-writer", daemon=False)
        self._result = {}
        self._fd = None
        self._created = False
        self._header_written = False
        self._sealed = False
        self._offset = 0
        self._size = 0
        self._count = 0
        self._preview = deque()
        self._preview_bytes = 0
        self._blobs = {}

    def start(self):
        self._thread.start()

    def wait_ready(self):
        self._ready.wait()
        if self._queue.failure is not None:
            raise self._queue.failure

    def submit(self, body, raw=None):
        size = len(body) + (len(raw) if raw is not None else 0) + (512 if raw is not None else 0)
        if self._queue.failure is not None:
            return False
        return self._queue.put((body, raw), size)

    def close(self, summary, deadline=None):
        self._queue.close(summary, deadline)

    def join(self):
        self._thread.join()
        return dict(self._result)

    @property
    def failure(self):
        return self._queue.failure

    def _write_all(self, data):
        view = memoryview(data)
        while view:
            written = os.write(self._fd, view)
            if written <= 0:
                raise OSError("Capture write made no progress")
            view = view[written:]

    def _write_row(self, data, *, reserve=0):
        if self._size + len(data) + reserve > MAX_CAPTURE_BYTES:
            raise OperationError("CAPTURE_LIMIT", "Capture byte limit reached")
        self.run.check_quota(len(data))
        self._write_all(data)
        self._offset += len(data)
        self._size += len(data)

    def _blob(self, raw, relative, digest, path):
        if digest in self._blobs:
            return self._blobs[digest]
        if path.exists():
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                mode = None
            if mode is None or not stat.S_ISREG(mode):
                raise OperationError("SECURITY_DENIAL", "Capture blob must be a regular file")
            if path.stat().st_size != len(raw) or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise OperationError("LOG_FORMAT", "Capture blob digest mismatch")
            self.run.register(relative, media_type="application/octet-stream")
        else:
            self.run.write(relative, raw)
            self._size += len(raw)
        self._blobs[digest] = relative
        return relative

    def _persist(self, item):
        body, raw = item
        record = json.loads(body)
        relative = digest = blob_path = None
        new_blob_bytes = 0
        if raw is None:
            data = body
        elif len(raw) <= INLINE_RAW_BYTES:
            record["raw"] = {"encoding": "base64", "sha256": hashlib.sha256(raw).hexdigest(),
                             "size_bytes": len(raw), "data": base64.b64encode(raw).decode("ascii")}
            data = (_json(record) + "\n").encode()
        else:
            digest = hashlib.sha256(raw).hexdigest()
            relative = "captures/blobs/" + digest
            blob_path = self.run.file(relative)
            if digest not in self._blobs and not blob_path.exists():
                new_blob_bytes = len(raw)
            record["raw"] = {"encoding": "binary", "sha256": digest,
                             "size_bytes": len(raw), "path": relative}
            data = (_json(record) + "\n").encode()
        if len(data) > MAX_CAPTURE_RECORD_BYTES:
            raise OperationError("CAPTURE_LIMIT", "Capture record exceeds the query limit")
        reserve = CAPTURE_FOOTER_RESERVE_BYTES
        if self._size + len(data) + new_blob_bytes + reserve > MAX_CAPTURE_BYTES:
            raise OperationError("CAPTURE_LIMIT", "Capture byte limit reached")
        if relative is not None:
            self._blob(raw, relative, digest, blob_path)
        self._write_row(data, reserve=reserve)
        encoded = _json(record).encode()
        if len(encoded) <= WRITER_PREVIEW_BYTES:
            self._preview.append(record)
            self._preview_bytes += len(encoded)
            while len(self._preview) > 200 or self._preview_bytes > WRITER_PREVIEW_BYTES:
                removed = self._preview.popleft()
                self._preview_bytes -= len(_json(removed).encode())
        self._count += 1

    def _run(self):
        try:
            path = self.run.file(self.relative)
            self._fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            self._created = True
            header = (_json({"kind": "header", "schema_version": 1, "capture_id": self.capture_id,
                "run_id": self.run.run_id, "origin_monotonic_ns": self.origin_ns, "topics": self.topics,
                "native_memory_bounded": False}) + "\n").encode()
            self._write_row(header, reserve=CAPTURE_FOOTER_RESERVE_BYTES)
            self._header_written = True
            self._ready.set()
            summary = None
            while True:
                item = self._queue.get()
                if item is None:
                    break
                payload, size = item
                deadline = self._queue.deadline
                if deadline is not None and time.monotonic() >= deadline:
                    self._queue.complete(size)
                    self._queue.discard_pending()
                    summary = dict(self._queue.summary or {})
                    summary.update(partial=True, error="CAPTURE_FINALIZE_TIMEOUT", backpressure=True)
                    break
                try:
                    self._persist(payload)
                finally:
                    self._queue.complete(size)
            if summary is None:
                summary = dict(self._queue.summary or {})
            footer = {"kind": "summary", "sample_count": self._count,
                      "partial": bool(summary.get("partial")), "error": summary.get("error"),
                      "filtered": dict(summary.get("filtered") or {}),
                      "possible_upstream_loss": bool(summary.get("possible_upstream_loss")),
                      "upstream_loss_count": None, "backpressure": bool(summary.get("backpressure"))}
            self._write_row((_json(footer) + "\n").encode())
            os.fsync(self._fd)
            os.close(self._fd)
            self._fd = None
            self._sealed = True
            artifact = self.run.register(self.relative, media_type="application/x-ndjson")
            self.run.update(nt_capture={"capture_id": self.capture_id,
                                        "partial": bool(summary.get("partial")),
                                        "error": summary.get("error")})
            self._result = {"artifact": artifact, "sample_count": self._count, "bytes": self._size,
                            "samples": list(self._preview), "finalization_error": summary.get("error")}
        except BaseException as exc:
            failure = exc if isinstance(exc, OperationError) else OperationError(
                "CAPTURE_WRITE_FAILED", str(exc) or type(exc).__name__)
            self._queue.abort(failure)
            recovered = self._sealed and self._header_written
            if self._fd is not None:
                try:
                    os.ftruncate(self._fd, self._offset)
                    os.fsync(self._fd)
                    os.close(self._fd)
                    recovered = self._header_written
                except BaseException:
                    recovered = False
                    try:
                        os.close(self._fd)
                    except BaseException:
                        pass
                self._fd = None
            if recovered:
                try:
                    artifact = self.run.register(self.relative, media_type="application/x-ndjson")
                    self._result = {"artifact": artifact, "sample_count": self._count,
                                    "bytes": self._size, "samples": list(self._preview)}
                except BaseException:
                    pass
            elif self._created:
                try:
                    self.run.file(self.relative).unlink()
                except BaseException:
                    pass
            try:
                self.run.update(nt_capture={"capture_id": self.capture_id,
                                            "partial": True, "error": failure.code})
            except BaseException:
                pass
        finally:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
            self._ready.set()


def _topics(names):
    if not isinstance(names, (list, tuple)) or not 1 <= len(names) <= 32 or any(not isinstance(n, str) or not n or len(n) > 1024 for n in names):
        raise OperationError("INVALID_ARGUMENT", "Require 1–32 exact topic names")
    return list(dict.fromkeys(names))


def _page(offset, limit):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise OperationError("INVALID_ARGUMENT", "Invalid page bounds")


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


SCHEMA_MARKER = '/.schema/'


def _schema_key(name):
    """Return the schema suffix for a root or namespaced schema topic."""
    if not isinstance(name, str):
        return None
    index = name.find(SCHEMA_MARKER)
    if index < 0:
        return None
    key = name[index + len(SCHEMA_MARKER):]
    if not key or (not key.startswith("proto:") and '/' in key):
        return None
    return key


def _schema_namespace(name):
    """Return the namespace directory containing a schema topic."""
    if not isinstance(name, str):
        return None
    index = name.find(SCHEMA_MARKER)
    return name[:index + 1] if index >= 0 else None


def _topic_namespace(name):
    """Return the namespace directory containing a value topic."""
    if not isinstance(name, str) or '/' not in name:
        return '/'
    return name[:name.rfind('/') + 1]


CHASSIS_UNITS = {"vx": "m/s", "vy": "m/s", "omega": "rad/s"}


def _struct_units(type_str, schemas):
    """Return verified field units for an exactly matched struct schema."""
    if type_str != "struct:ChassisVelocities":
        return None
    supplied = schemas.get("struct:ChassisVelocities")
    if supplied is None or supplied.strip() != CHASSIS_SCHEMA.encode():
        return None
    return dict(CHASSIS_UNITS)


class Observer:
    """Subscribe-only facade; an injected instance is borrowed, not owned."""

    def __init__(self, host: str, port: int, *, instance=None):
        if not isinstance(host, str) or not host or type(port) is not int or not 1 <= port <= 65535:
            raise OperationError("INVALID_ARGUMENT", "Invalid configured NT endpoint")
        adapter = self._nt = native.ntcore()
        self._owned = instance is None
        self._instance = instance if instance is not None else adapter.create_instance()
        self._closed = False
        self._watching = False
        self._catalog = {}
        self._latest = {}
        self._schema_sources = {}
        self._schema_bytes = 0
        self._generation = 0
        self._connected = False
        self._overflow = False
        self._schema_subscribers = {}
        self._decoder = Decoder()
        self._origin_ns = time.monotonic_ns()
        self._native_now = adapter.native_now
        self._discovery = adapter.multi_subscriber(
            self._instance, [""], adapter.pub_sub_options(topicsOnly=True))
        self._poller = adapter.module.NetworkTableListenerPoller(self._instance)
        flags = adapter.flags()
        adapter.add_listener(self._poller, self._discovery, flags["topic"] | flags["immediate"])
        adapter.add_connection_listener(self._poller, True)
        adapter.add_time_sync_listener(self._poller, True)
        self._clock = {"server_offset_us": None, "rtt_us": None, "valid": False}
        if self._owned:
            adapter.set_server(self._instance, host, port)
            adapter.start_client(self._instance, "wpilib-agent-observer-" + str(uuid4()))

    def _live(self):
        if self._closed:
            raise OperationError("NT_DISCONNECTED", "Observer is closed")

    def _pump(self):
        self._live()
        flags = self._nt.flags()
        for event in self._nt.read_queue(self._poller):
            if event.flags & flags["connection"]:
                connected = self._nt.is_connected(self._instance)
                if connected != self._connected:
                    self._generation += 1
                    self._latest.clear()
                    self._schema_subscribers.clear()
                    self._schema_sources.clear()
                    self._schema_bytes = 0
                self._connected = connected
            elif event.flags & flags["time_sync"]:
                data = event.data
                offset, rtt, valid = self._nt.time_sync(data)
                self._clock = {"server_offset_us": offset, "rtt_us": rtt, "valid": bool(valid)}
            elif event.flags & flags["topic"]:
                info = event.data
                old = self._catalog.get(info.name)
                removed = bool(event.flags & flags["unpublish"])
                generation = old["generation"] if old else 0
                if removed or old is None or old["removed"] or old["type"] != info.type_str:
                    generation += 1
                    self._latest.pop(info.name, None)
                    schema_key = _schema_key(info.name)
                    if schema_key is not None and old is not None:
                        subscriber = self._schema_subscribers.pop(info.name, None)
                        close = getattr(subscriber, "close", None)
                        if callable(close):
                            try:
                                close()
                            except Exception:
                                pass
                        self._forget_schema(info.name)
                if old is None and len(self._catalog) >= 10000:
                    self._overflow = True
                    continue
                try:
                    properties = json.loads(info.properties)
                except (ValueError, TypeError):
                    properties = {}
                self._catalog[info.name] = {"name": info.name, "type": info.type_str,
                    "generation": generation, "removed": removed, "properties": properties,
                    "unit": properties.get("unit"), "retained": bool(properties.get("retained", False)),
                    "publisher_identity": None}
        self._connected = self._nt.is_connected(self._instance)
        for name, item in self._catalog.items():
            if _schema_key(name) is None or item['removed'] or name in self._schema_subscribers:
                continue
            if len(self._schema_subscribers) < 256:
                self._schema_subscribers[name] = self._subscribe(name)
        for name, subscriber in list(self._schema_subscribers.items()):
            item = self._catalog.get(name)
            if item is None or item['removed']:
                del self._schema_subscribers[name]
                continue
            for value in self._nt.read_queue(subscriber):
                raw = self._nt.value_raw(value)
                if isinstance(raw, (bytes, bytearray)) and len(raw) <= MAX_VALUE_BYTES:
                    key = _schema_key(name)
                    old = self._schema_sources.get(name)
                    old_size = len(old[2]) if old is not None else 0
                    data = bytes(raw)
                    if self._schema_bytes - old_size + len(data) <= 4 * 1024 * 1024:
                        self._schema_sources[name] = (key, item["generation"], data)
                        self._schema_bytes += len(data) - old_size
    def _forget_schema(self, name):
        source = self._schema_sources.pop(name, None)
        if source is not None:
            self._schema_bytes -= len(source[2])

    def _schema_map(self, name):
        """Return unambiguous active schemas visible to a topic.

        Root schemas are fallbacks. Differing non-root definitions that both
        apply make the key ambiguous and are omitted rather than decoded.
        """
        topic_namespace = _topic_namespace(name)
        specific = {}
        root = {}
        for source_name, (key, generation, data) in self._schema_sources.items():
            item = self._catalog.get(source_name)
            if item is None or item['removed'] or item['generation'] != generation:
                continue
            namespace = _schema_namespace(source_name)
            if namespace is None or not topic_namespace.startswith(namespace):
                continue
            candidates = root if namespace == '/' else specific
            candidates.setdefault(key, set()).add(data)
        result = {}
        for key, values in specific.items():
            if len(values) == 1:
                result[key] = values.pop()
        for key, values in root.items():
            if key not in specific and len(values) == 1:
                result[key] = values.pop()
        return result

    @property
    def connected(self):
        self._pump()
        return self._connected

    async def close(self):
        self.close_native()

    def close_native(self):
        if self._closed:
            return
        self._schema_subscribers.clear()
        self._closed = True
        self._poller.close()
        self._discovery.close()
        if self._owned:
            self._nt.stop_client(self._instance)
            self._nt.destroy_instance(self._instance)
        self._latest.clear()
        self._schema_sources.clear()

    def list_topics(self, *, prefix="", glob=None, type_filter=None, include_retained=True, offset=0, limit=50):
        _page(offset, limit)
        self._pump()
        rows = [dict(v) for k, v in sorted(self._catalog.items()) if not v["removed"] and k.startswith(prefix)
                and (glob is None or fnmatch.fnmatchcase(k, glob))
                and (type_filter is None or v["type"] == type_filter)
                and (include_retained or not v["retained"])]
        return {"topics": rows[offset:offset + limit], "total": len(rows), "offset": offset,
                "next_offset": offset + limit if offset + limit < len(rows) else None,
                "complete": not self._overflow, "catalog_overflow": self._overflow,
                "connected": self._connected, "connection_generation": self._generation}

    def _subscribe(self, name):
        item = self._catalog.get(name)
        return self._nt.generic_subscribe(self._nt.get_topic(self._instance, name),
            item["type"] if item else "",
            self._nt.pub_sub_options(sendAll=True, keepDuplicates=True, pollStorage=128, periodic=0.02))

    def _sample_value(self, name, value, *, initial=False):
        item = self._catalog.get(name)
        if not item or item["removed"] or not self._nt.value_is_valid(value):
            return None, None
        raw = self._nt.value_raw(value)
        size = self._nt.value_size(value)
        local_time = self._nt.value_time(value)
        server_time = self._nt.value_server_time(value)
        schemas = self._schema_map(name)
        if size > MAX_VALUE_BYTES:
            decoded = {"status": "VALUE_TOO_LARGE", "size_bytes": size, "omitted": True}
        else:
            decoded = self._decoder.decode(item["type"], raw, schemas)
        unit = item.get("unit") or _struct_units(item["type"], schemas) or "unitless"
        sample = {"topic": name, "type": item["type"], "unit": unit, "generation": item["generation"],
                  "connection_generation": self._generation, "receive_us": (time.monotonic_ns() - self._origin_ns) // 1000,
                  "local_time_us": local_time if local_time > 0 else None,
                  "server_time_us": server_time if server_time > 0 else None,
                  "clock": dict(self._clock), "value": decoded, "initial": initial}
        native_now = self._native_now()
        if 0 < local_time <= native_now:
            sample["value_monotonic_us"] = sample["receive_us"] - (native_now - local_time)
            sample["age_basis"] = "client_timestamp_calibrated_to_monotonic"
        else:
            sample["value_monotonic_us"] = sample["receive_us"]
            sample["age_basis"] = "receipt"
        self._latest[name] = sample
        detached = bytes(raw) if isinstance(raw, (bytes, bytearray)) and size <= MAX_VALUE_BYTES else None
        return sample, detached

    def _sample(self, name, value, *, initial=False):
        sample, _ = self._sample_value(name, value, initial=initial)
        return sample

    async def get(self, topics, max_age_s=2):
        names = _topics(topics)
        if not isinstance(max_age_s, (int, float)) or not math.isfinite(max_age_s) or max_age_s < 0:
            raise OperationError("INVALID_ARGUMENT", "Invalid maximum value age")
        self._pump()
        subscribers = {name: self._subscribe(name) for name in names}
        try:
            deadline = time.monotonic() + 0.25
            while True:
                self._pump()
                for name, sub in subscribers.items():
                    for value in self._nt.read_queue(sub):
                        self._sample(name, value, initial=True)
                if all(n in self._latest for n in names) or time.monotonic() >= deadline or not self._connected:
                    break
                await asyncio.sleep(0.01)
            now_us = (time.monotonic_ns() - self._origin_ns) // 1000
            rows = []
            for name in names:
                item, latest = self._catalog.get(name), self._latest.get(name)
                age = (now_us - latest["value_monotonic_us"]) / 1e6 if latest else None
                state = ("disconnected" if not self._connected else "removed" if item and item["removed"] else
                         "never_observed" if latest is None else "stale" if age > max_age_s else "fresh")
                rows.append({"topic": name, "state": state, "age_s": age,
                             "age_basis": latest["age_basis"] if latest else None,
                             "connected": self._connected, "sample": latest})
            return {"values": rows, "connection_generation": self._generation}
        finally:
            subscribers.clear()

    async def capture(self, run, topics, duration_s=5, sample_limit=10000, max_rate_hz=100, on_stop=None):
        names = _topics(topics)
        if not isinstance(duration_s, (int, float)) or not math.isfinite(duration_s) or not 0 < duration_s <= 123 or type(sample_limit) is not int or not 1 <= sample_limit <= 100000 or not isinstance(max_rate_hz, (int, float)) or not math.isfinite(max_rate_hz) or not 1 <= max_rate_hz <= 200:
            raise OperationError("INVALID_ARGUMENT", "Invalid capture limits")
        self._pump()
        if self._watching:
            raise OperationError("BUSY", "Only one capture per connection")
        if not self._connected:
            raise OperationError("NT_DISCONNECTED", "NT connection is not connected")
        self._watching = True
        capture_id = str(uuid4())
        relative = "captures/" + capture_id + ".jsonl"
        subscribers = {}
        counts = {"rate_filtered": 0, "value_omitted": 0, "sample_limit": 0}
        last = {}
        sequence = admitted = 0
        possible_loss = False
        backpressure = False
        error = None
        initial = set()
        connection_generation = self._generation
        writer = _CaptureWriter(run, relative, capture_id, names, self._origin_ns)
        writer_started = False
        result = {}
        started = time.monotonic()
        try:
            writer.start()
            writer_started = True
            writer.wait_ready()
            started = time.monotonic()
            while time.monotonic() - started < duration_s:
                self._pump()
                if writer.failure is not None:
                    error = writer.failure.code
                    break
                if not self._connected or self._generation != connection_generation:
                    error = "NT_DISCONNECTED"
                    break
                for name in names:
                    item = self._catalog.get(name)
                    if not item or item["removed"]:
                        subscribers.pop(name, None)
                        continue
                    identity = (item["generation"], item["type"])
                    if name not in subscribers or subscribers[name][0] != identity:
                        subscribers[name] = (identity, self._subscribe(name))
                        initial.discard(name)
                    values = list(self._nt.read_queue(subscribers[name][1]))
                    if len(values) >= 128:
                        possible_loss = True
                        if error is None:
                            error = "POSSIBLE_UPSTREAM_LOSS"
                    for value in values:
                        sample, raw = self._sample_value(name, value, initial=name not in initial)
                        if sample is None:
                            continue
                        initial.add(name)
                        sequence += 1
                        sample["seq"] = sequence
                        rate_time = sample["server_time_us"] or sample["receive_us"]
                        if not sample["initial"] and rate_time - last.get(name, -10**18) < 1e6 / max_rate_hz:
                            counts["rate_filtered"] += 1
                            continue
                        if admitted >= sample_limit:
                            counts["sample_limit"] += 1
                            continue
                        last[name] = rate_time
                        decoded = sample.get("value")
                        if isinstance(decoded, dict) and decoded.get("status") == "VALUE_TOO_LARGE":
                            counts["value_omitted"] += 1
                        elif raw is not None and len(raw) > MAX_VALUE_BYTES:
                            raw = None
                            counts["value_omitted"] += 1
                        body = (_json({"kind": "sample", **sample}) + "\n").encode()
                        if len(body) > MAX_CAPTURE_RECORD_BYTES:
                            raise OperationError("CAPTURE_LIMIT", "Capture record exceeds the query limit")
                        if not writer.submit(body, raw):
                            if writer.failure is not None:
                                raise writer.failure
                            backpressure = True
                            error = "CAPTURE_BACKPRESSURE"
                            break
                        admitted += 1
                    if backpressure:
                        break
                if backpressure:
                    break
                if admitted >= sample_limit:
                    error = "SAMPLE_LIMIT"
                    break
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            error = "CANCELLED"
            raise
        except OperationError as exc:
            error = exc.code
        finally:
            for subscriber in subscribers.values():
                close = getattr(subscriber[1], "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            subscribers.clear()
            if error is not None and on_stop is not None:
                try:
                    await on_stop({"code": error, "capture_id": capture_id})
                except Exception:
                    pass
            if writer_started:
                deadline = min(started + 124.0, time.monotonic() + WRITER_FINALIZE_SECONDS)
                writer.close({"partial": error is not None, "error": error, "filtered": counts,
                              "possible_upstream_loss": possible_loss, "backpressure": backpressure},
                             deadline=deadline)
                result = writer.join()
                if writer.failure is not None:
                    error = writer.failure.code
                elif result.get("finalization_error"):
                    error = result["finalization_error"]
                elif int(result.get("sample_count", 0)) < admitted:
                    error = "CAPTURE_FINALIZE_TIMEOUT"
            self._watching = False
        artifact = result.get("artifact") or {}
        committed = int(result.get("sample_count", 0))
        size = int(result.get("bytes", 0))
        if error is not None:
            try:
                run.finish("failed", partial=True, error={"code": error, "message": "Capture is partial"})
            except (OperationError, OSError) as finalize_error:
                raise OperationError(error, "Capture stopped and its run manifest could not be finalized",
                                     manifest_error=type(finalize_error).__name__) from finalize_error
        if error is not None and not artifact.get("path"):
            raise writer.failure or OperationError(error, "Capture produced no consumable artifact",
                                                   capture_id=capture_id, admitted_samples=admitted,
                                                   committed_samples=committed)
        return {"capture_id": capture_id, **artifact, "sample_count": committed, "bytes": size,
                "partial": error is not None, "error": error, "classification": error,
                "filtered": counts, "possible_upstream_loss": possible_loss, "upstream_loss_count": None,
                "native_memory_bounded": False, "samples": list(result.get("samples") or []),
                "admitted_samples": admitted, "committed_samples": committed, "backpressure": backpressure,
                "unobserved_topics": [n for n in names if n not in initial]}


def query(path, *, topics=None, start_us=None, end_us=None, aggregation=None, offset=0, limit=50):
    """Stream capture evidence only; never reconnect or synthesize updates."""
    _page(offset, limit)
    if topics is not None:
        topics = set(_topics(topics))
    if aggregation not in (None, "min", "max", "mean", "last", "transitions"):
        raise OperationError("INVALID_ARGUMENT", "Unsupported aggregation")
    if any(v is not None and (type(v) is not int or v < 0) for v in (start_us, end_us)) or start_us is not None and end_us is not None and end_us < start_us:
        raise OperationError("INVALID_ARGUMENT", "Invalid receive-time interval")
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise OperationError("ARTIFACT_NOT_FOUND", "Capture is not a regular owned artifact")
    if path.stat().st_size > MAX_CAPTURE_BYTES:
        raise OperationError("LOG_FORMAT", "Capture exceeds byte limit")
    rows, stats, previous = [], {}, {}
    total = 0
    last_order = (-1, -1)
    try:
        with path.open("rb") as stream:
            for line in stream:
                if len(line) > 2 * MAX_VALUE_BYTES:
                    raise ValueError("Oversized capture record")
                record = json.loads(line)
                if record.get("kind") != "sample":
                    continue
                name, stamp = record["topic"], record["receive_us"]
                order = (stamp, record["seq"])
                if order < last_order:
                    raise ValueError("Capture receive order reversed")
                last_order = order
                if topics is not None and name not in topics or start_us is not None and stamp < start_us or end_us is not None and stamp > end_us:
                    continue
                if aggregation is None:
                    if offset <= total < offset + limit:
                        rows.append(record)
                    total += 1
                    continue
                value = record["value"]
                state = stats.setdefault(name, {"count": 0, "sum": 0.0, "min": None, "max": None, "last": None, "transitions": 0})
                identity = (record["connection_generation"], record["generation"])
                old = previous.get(name)
                if old is not None and old[0] == identity and not record["initial"] and old[1] != value:
                    state["transitions"] += 1
                previous[name] = (identity, value)
                state["last"] = value
                if type(value) in (int, float) and math.isfinite(value):
                    state["count"] += 1
                    state["sum"] += value
                    state["min"] = value if state["min"] is None else min(state["min"], value)
                    state["max"] = value if state["max"] is None else max(state["max"], value)
        if aggregation:
            all_rows = [{"topic": name, "aggregation": aggregation,
                         "value": (s["sum"] / s["count"] if s["count"] else None) if aggregation == "mean" else s[aggregation],
                         "numeric_count": s["count"], "status": "inconclusive" if aggregation in ("min", "max", "mean") and not s["count"] else "observed"}
                        for name, s in sorted(stats.items())]
            total, rows = len(all_rows), all_rows[offset:offset + limit]
        return {"records": rows, "total": total, "offset": offset,
                "next_offset": offset + limit if offset + limit < total else None,
                "status": "observed" if total else "inconclusive", "time_basis": "host_monotonic_receive_us"}
    except (ValueError, KeyError, TypeError, UnicodeError) as exc:
        raise OperationError("LOG_FORMAT", "Invalid capture artifact", reason=str(exc)) from exc
