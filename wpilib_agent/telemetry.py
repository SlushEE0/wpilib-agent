"""Read-only NT4 observation and bounded, self-contained capture evidence.

Receive times are host monotonic times, never robot-cycle timestamps. Native NT
queue overflow is not measurable; a full drain is evidence of *possible* loss.
"""
from __future__ import annotations

import asyncio
from collections import deque
import fnmatch
import hashlib
import json
import math
from pathlib import Path
import time
from uuid import uuid4

from .logs import Decoder
from .workspace import OperationError

MAX_CAPTURE_BYTES = 32 * 1024 * 1024
MAX_VALUE_BYTES = 1024 * 1024


def _topics(names):
    if not isinstance(names, (list, tuple)) or not 1 <= len(names) <= 32 or any(not isinstance(n, str) or not n or len(n) > 1024 for n in names):
        raise OperationError("INVALID_ARGUMENT", "Require 1–32 exact topic names")
    return list(dict.fromkeys(names))


def _page(offset, limit):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise OperationError("INVALID_ARGUMENT", "Invalid page bounds")


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class Observer:
    """Subscribe-only facade; an injected instance is borrowed, not owned."""

    def __init__(self, host: str, port: int, *, instance=None):
        if not isinstance(host, str) or not host or type(port) is not int or not 1 <= port <= 65535:
            raise OperationError("INVALID_ARGUMENT", "Invalid configured NT endpoint")
        try:
            import ntcore
        except ImportError as exc:
            raise OperationError("RUNTIME_UNAVAILABLE", "Install the pinned runtime extra") from exc
        self._nt = ntcore
        self._owned = instance is None
        self._instance = instance if instance is not None else ntcore.NetworkTableInstance.create()
        self._closed = False
        self._watching = False
        self._catalog = {}
        self._latest = {}
        self._schemas = {}
        self._schema_bytes = 0
        self._generation = 0
        self._connected = False
        self._overflow = False
        self._schema_subscribers = {}
        self._decoder = Decoder()
        self._origin_ns = time.monotonic_ns()
        from ntcore._ntcore import _now
        self._native_now = _now
        self._discovery = ntcore.MultiSubscriber(self._instance, [""], ntcore.PubSubOptions(topicsOnly=True))
        self._poller = ntcore.NetworkTableListenerPoller(self._instance)
        self._poller.addListener(self._discovery, ntcore.EventFlags.kTopic | ntcore.EventFlags.kImmediate)
        self._poller.addConnectionListener(True)
        self._poller.addTimeSyncListener(True)
        self._clock = {"server_offset_us": None, "rtt_us": None, "valid": False}
        if self._owned:
            self._instance.setServer(host, port)
            self._instance.startClient4("wpilib-agent-observer-" + str(uuid4()))

    def _live(self):
        if self._closed:
            raise OperationError("NT_DISCONNECTED", "Observer is closed")

    def _pump(self):
        self._live()
        flags = self._nt.EventFlags
        for event in self._poller.readQueue():
            if event.flags & flags.kConnection:
                connected = self._instance.isConnected()
                if connected != self._connected:
                    self._generation += 1
                    self._latest.clear()
                    self._schema_subscribers.clear()
                    self._schemas.clear()
                    self._schema_bytes = 0
                self._connected = connected
            elif event.flags & flags.kTimeSync:
                data = event.data
                self._clock = {"server_offset_us": getattr(data, "serverTimeOffset", None),
                               "rtt_us": getattr(data, "rtt2", None), "valid": bool(getattr(data, "valid", False))}
            elif event.flags & flags.kTopic:
                info = event.data
                old = self._catalog.get(info.name)
                removed = bool(event.flags & flags.kUnpublish)
                generation = old["generation"] if old else 0
                if removed or old is None or old["removed"] or old["type"] != info.type_str:
                    generation += 1
                    self._latest.pop(info.name, None)
                    if info.name.startswith('/.schema/'):
                        key = info.name.removeprefix('/.schema/')
                        self._schema_bytes -= len(self._schemas.pop(key, b''))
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
        self._connected = self._instance.isConnected()
        for name, item in self._catalog.items():
            if not name.startswith('/.schema/') or item['removed'] or name in self._schema_subscribers:
                continue
            if len(self._schema_subscribers) < 256:
                self._schema_subscribers[name] = self._subscribe(name)
        for name, subscriber in list(self._schema_subscribers.items()):
            item = self._catalog.get(name)
            if item is None or item['removed']:
                del self._schema_subscribers[name]
                continue
            for value in subscriber.readQueue():
                raw = value.value()
                if isinstance(raw, (bytes, bytearray)) and len(raw) <= MAX_VALUE_BYTES:
                    key = name.removeprefix('/.schema/')
                    old_size = len(self._schemas.get(key, b''))
                    if self._schema_bytes - old_size + len(raw) <= 4 * 1024 * 1024:
                        self._schemas[key] = bytes(raw)
                        self._schema_bytes += len(raw) - old_size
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
            self._instance.stopClient()
            self._nt.NetworkTableInstance.destroy(self._instance)
        self._latest.clear()
        self._schemas.clear()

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
        return self._instance.getTopic(name).genericSubscribe(item["type"] if item else "",
            self._nt.PubSubOptions(sendAll=True, keepDuplicates=True, pollStorage=128, periodic=0.02))

    def _sample(self, name, value, *, initial=False):
        item = self._catalog.get(name)
        if not item or item["removed"] or not value.isValid():
            return None
        raw = value.value()
        if value.size() > MAX_VALUE_BYTES:
            decoded = {"status": "VALUE_TOO_LARGE", "size_bytes": value.size(), "omitted": True}
        else:
            decoded = self._decoder.decode(item["type"], raw, self._schemas)
        sample = {"topic": name, "type": item["type"], "unit": item.get("unit") or "unitless", "generation": item["generation"],
                  "connection_generation": self._generation, "receive_us": (time.monotonic_ns() - self._origin_ns) // 1000,
                  "local_time_us": value.time() if value.time() > 0 else None,
                  "server_time_us": value.server_time() if value.server_time() > 0 else None,
                  "clock": dict(self._clock), "value": decoded, "initial": initial}
        native_now = self._native_now()
        if 0 < value.time() <= native_now:
            sample["value_monotonic_us"] = sample["receive_us"] - (native_now - value.time())
            sample["age_basis"] = "client_timestamp_calibrated_to_monotonic"
        else:
            sample["value_monotonic_us"] = sample["receive_us"]
            sample["age_basis"] = "receipt"
        self._latest[name] = sample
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
                    for value in sub.readQueue():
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

    async def capture(self, run, topics, duration_s=5, sample_limit=10000, max_rate_hz=100):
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
        path = run.file(relative)
        subscribers = {}
        ring = deque(maxlen=200)
        counts = {"rate_filtered": 0, "value_omitted": 0, "sample_limit": 0}
        last = {}
        artifact = {}
        sequence = size = count = 0
        possible_loss = False
        error = None
        initial = set()
        started = time.monotonic()
        connection_generation = self._generation
        def emit(stream, record):
            nonlocal size
            data = (_json(record) + "\n").encode()
            if size + len(data) > MAX_CAPTURE_BYTES:
                raise OperationError("CAPTURE_LIMIT", "Capture byte limit reached")
            run.check_quota(len(data))
            stream.write(data)
            size += len(data)
        try:
            with path.open("xb") as stream:
                emit(stream, {"kind": "header", "schema_version": 1, "capture_id": capture_id,
                    "run_id": run.run_id, "origin_monotonic_ns": self._origin_ns, "topics": names,
                    "native_memory_bounded": False})
                while time.monotonic() - started < duration_s:
                    self._pump()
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
                        values = subscribers[name][1].readQueue()
                        possible_loss |= len(values) >= 128
                        for value in values:
                            sample = self._sample(name, value, initial=name not in initial)
                            if sample is None:
                                continue
                            initial.add(name)
                            sequence += 1
                            sample["seq"] = sequence
                            rate_time = sample["server_time_us"] or sample["receive_us"]
                            if not sample["initial"] and rate_time - last.get(name, -10**18) < 1e6 / max_rate_hz:
                                counts["rate_filtered"] += 1
                                continue
                            if count >= sample_limit:
                                counts["sample_limit"] += 1
                                continue
                            last[name] = rate_time
                            raw = value.value()
                            if value.size() > MAX_VALUE_BYTES:
                                counts["value_omitted"] += 1
                            elif isinstance(raw, (bytes, bytearray)):
                                digest = hashlib.sha256(raw).hexdigest()
                                if len(raw) > MAX_VALUE_BYTES:
                                    counts["value_omitted"] += 1
                                else:
                                    blob_relative = "captures/blobs/" + digest
                                    if not run.file(blob_relative).exists():
                                        if size + len(raw) > MAX_CAPTURE_BYTES:
                                            raise OperationError("CAPTURE_LIMIT", "Capture blob limit reached")
                                        run.write(blob_relative, bytes(raw))
                                        size += len(raw)
                                    sample["raw"] = {"encoding": "binary", "sha256": digest,
                                                     "size_bytes": len(raw), "path": blob_relative}
                            emit(stream, {"kind": "sample", **sample})
                            ring.append(sample)
                            count += 1
                    if count >= sample_limit:
                        error = "SAMPLE_LIMIT"
                        break
                    await asyncio.sleep(0.01)
                emit(stream, {"kind": "summary", "sample_count": count, "partial": error is not None,
                              "error": error, "filtered": counts, "possible_upstream_loss": possible_loss,
                              "upstream_loss_count": None})
        except asyncio.CancelledError:
            error = "CANCELLED"
            raise
        except OperationError as exc:
            error = exc.code
        finally:
            subscribers.clear()
            self._watching = False
            if path.exists():
                artifact = run.register(relative, media_type="application/x-ndjson")
                run.update(nt_capture={"capture_id": capture_id, "partial": error is not None, "error": error})
        return {"capture_id": capture_id, **artifact, "sample_count": count, "bytes": size,
                "partial": error is not None, "error": error, "filtered": counts,
                "possible_upstream_loss": possible_loss, "upstream_loss_count": None,
                "native_memory_bounded": False, "samples": list(ring),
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
