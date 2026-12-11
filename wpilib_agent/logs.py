"""Read-only WPILOG evidence. Callers authorize paths before invoking this module."""
from __future__ import annotations

import bisect
import hashlib
import math
from pathlib import Path
import stat
import struct
import time

from . import native
from .workspace import OperationError

MAX_FILE = 512 * 1024 * 1024
MAX_VALUE = 1024 * 1024
BUDGET_S = 10


def _json(value):
    if isinstance(value, float) and not math.isfinite(value):
        return {"special_value": "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")}
    if isinstance(value, (list, tuple)):
        return [_json(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json(v) for k, v in value.items()}
    return value


class Decoder:
    """Decode native values or WPILOG raw payloads, without network code loading."""

    @staticmethod
    def decode(type_str, value, schemas=None):
        schemas = schemas or {}
        if not isinstance(value, (bytes, bytearray, memoryview)):
            return _json(value)
        raw = bytes(value)
        opaque = {"encoding": "opaque", "type": type_str, "size": len(raw),
                  "sha256": hashlib.sha256(raw).hexdigest(), "diagnostic": "SCHEMA_UNSUPPORTED"}
        if len(raw) > MAX_VALUE:
            return {**opaque, "diagnostic": "VALUE_TOO_LARGE"}
        try:
            if type_str in ("string", "json"):
                return raw.decode("utf-8", errors="strict")
            formats = {"boolean": "?", "int64": "q", "int": "q", "float": "f", "double": "d"}
            array = type_str.endswith("[]")
            base = type_str[:-2] if array else type_str
            if base in formats:
                size = struct.calcsize("<" + formats[base])
                if len(raw) % size or (not array and len(raw) != size):
                    raise ValueError("Invalid primitive length")
                values = [v[0] for v in struct.iter_unpack("<" + formats[base], raw)]
                return _json(values if array else values[0])
            if type_str == "string[]":
                def integer(offset):
                    if offset + 4 > len(raw):
                        raise ValueError("Truncated string array")
                    return struct.unpack_from("<I", raw, offset)[0]
                count, offset, values = integer(0), 4, []
                if count > len(raw) // 4:
                    raise ValueError("Invalid string count")
                for _ in range(count):
                    length = integer(offset)
                    offset += 4
                    if offset + length > len(raw):
                        raise ValueError("Truncated string")
                    values.append(raw[offset:offset + length].decode("utf-8"))
                    offset += length
                if offset != len(raw):
                    raise ValueError("Trailing string bytes")
                return values
            if type_str.startswith("struct:"):
                name = type_str[7:].removesuffix("[]")
                if name == "ChassisVelocities":
                    supplied = schemas.get("struct:ChassisVelocities", schemas.get("ChassisVelocities"))
                    if supplied is None or supplied.strip() != CHASSIS_SCHEMA.encode():
                        return opaque
                    return _chassis(raw, array)
                adapter = native.structs()
                if name not in ("Pose2d", "Rotation2d", "Translation2d", "Pose3d"):
                    return opaque
                cls = adapter.geometry_class(name)
                if cls is None:
                    return opaque
                required = {"struct:" + adapter.type_name(cls): adapter.schema(cls)}
                adapter.for_each_nested(cls, lambda key, schema: required.__setitem__(key, schema))
                for key, expected in required.items():
                    supplied = schemas.get(key, schemas.get(key.removeprefix("struct:")))
                    if supplied is None or supplied.decode("utf-8").strip() != expected.strip():
                        return opaque
                size = adapter.size(cls)
                if len(raw) % size or (not array and len(raw) != size):
                    return opaque
                decoded = [adapter.geometry_json(name, adapter.unpack(cls, raw[i:i + size]))
                           for i in range(0, len(raw), size)]
                return _json(decoded if array else decoded[0])
            if type_str.startswith("proto:"):
                from google.protobuf import descriptor_pb2, descriptor_pool, message_factory, json_format
                if len(schemas) > 256 or sum(len(v) for v in schemas.values()) > 4 * MAX_VALUE:
                    return opaque
                pending = {}
                fields = 0
                def count_fields(messages):
                    return sum(len(m.field) + count_fields(m.nested_type) for m in messages)
                for key, data in schemas.items():
                    if not key.startswith("proto:"):
                        continue
                    descriptor = descriptor_pb2.FileDescriptorProto.FromString(data)
                    fields += count_fields(descriptor.message_type)
                    if not descriptor.name or len(descriptor.dependency) > 64 or fields > 4096:
                        return opaque
                    if descriptor.name in pending and pending[descriptor.name] != descriptor:
                        return opaque
                    pending[descriptor.name] = descriptor
                pool = descriptor_pool.DescriptorPool()
                while pending:
                    advanced = False
                    for key, descriptor in list(pending.items()):
                        try:
                            pool.Add(descriptor)
                        except Exception:
                            continue
                        del pending[key]
                        advanced = True
                    if not advanced:
                        return opaque
                cls = message_factory.GetMessageClass(pool.FindMessageTypeByName(type_str[6:]))
                message = cls.FromString(raw)
                return _json(json_format.MessageToDict(message, preserving_proto_field_name=True))
        except (ImportError, ValueError, TypeError, KeyError, AttributeError, IndexError, struct.error):
            return opaque
        except Exception:
            # Descriptor and native struct parsers use extension-specific exceptions.
            return opaque
        return opaque


CHASSIS_SCHEMA = "double vx;double vy;double omega"


CHASSIS_FIELDS = ("vx", "vy", "omega")
CHASSIS_SIZE = 24


def _chassis(raw, array):
    """Decode the alpha `struct:ChassisVelocities` payload by exact layout.

    A missing or different schema was already rejected by the caller; only the
    known 24-byte little-endian layout decodes, everything else stays opaque.
    """
    opaque = {"encoding": "opaque", "type": "struct:ChassisVelocities", "size": len(raw),
              "sha256": hashlib.sha256(raw).hexdigest(), "diagnostic": "SCHEMA_UNSUPPORTED"}
    if len(raw) % CHASSIS_SIZE or (not array and len(raw) != CHASSIS_SIZE):
        return opaque
    def value(offset):
        return dict(zip(CHASSIS_FIELDS, struct.unpack_from("<3d", raw, offset)))
    decoded = [value(offset) for offset in range(0, len(raw), CHASSIS_SIZE)]
    return _json(decoded if array else decoded[0])


def _identity(path):
    path = Path(path)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or path.suffix.lower() != ".wpilog":
            raise OperationError("SECURITY_DENIAL", "Log must be a regular .wpilog file")
        if info.st_size > MAX_FILE:
            raise OperationError("LOG_FORMAT", "Log exceeds 512 MiB")
        return path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    except OSError as error:
        raise OperationError("ARTIFACT_NOT_FOUND", "Log file is unavailable") from error


def _validate(path, deadline):
    path, identity = _identity(path)
    digest = hashlib.sha256()
    records = 0
    def consume(stream, length):
        nonlocal digest
        while length:
            if time.monotonic() > deadline:
                raise OperationError("LOG_FORMAT", "Framing validation exceeded time budget", partial=True)
            chunk = stream.read(min(length, MAX_VALUE))
            if not chunk:
                raise OperationError("LOG_FORMAT", "Truncated WPILOG record", partial=True, record_index=records)
            digest.update(chunk)
            length -= len(chunk)
    with path.open("rb") as stream:
        header = stream.read(12)
        digest.update(header)
        if len(header) != 12 or header[:6] != b"WPILOG" or struct.unpack_from("<H", header, 6)[0] >> 8 != 1:
            raise OperationError("LOG_FORMAT", "Invalid or unsupported WPILOG header")
        extra = struct.unpack_from("<I", header, 8)[0]
        consume(stream, extra)
        while stream.tell() < identity[2]:
            first = stream.read(1)
            digest.update(first)
            flags = first[0]
            if flags & 0x80:
                raise OperationError("LOG_FORMAT", "Reserved WPILOG record header bit set", record_index=records)
            entry_len, size_len, timestamp_len = (flags & 3) + 1, ((flags >> 2) & 3) + 1, ((flags >> 4) & 7) + 1
            header = stream.read(entry_len + size_len + timestamp_len)
            digest.update(header)
            if len(header) != entry_len + size_len + timestamp_len:
                raise OperationError("LOG_FORMAT", "Truncated WPILOG record header", partial=True, record_index=records)
            length = int.from_bytes(header[entry_len:entry_len + size_len], "little")
            if length > identity[2] - stream.tell():
                raise OperationError("LOG_FORMAT", "Declared record extends beyond file", partial=True, record_index=records)
            consume(stream, length)
            records += 1
    if _identity(path)[1] != identity:
        raise OperationError("LOG_FORMAT", "Log changed during validation", partial=True)
    return {"path": str(path), "sha256": digest.hexdigest(), "size": identity[2], "record_count": records,
            "valid": True, "clock_basis": "recorded_log_timestamp_us", "identity": identity}


def validate_log(path):
    """Validate every record boundary, including the tail; never infer clean shutdown."""
    result = _validate(path, time.monotonic() + BUDGET_S)
    result.pop("identity")
    result["clean_shutdown"] = None
    return result


def inspect_log(path, *, keys=None, prefix="", start_us=None, end_us=None, offset=0, limit=50, cursor=None):
    """Inventory when keys is empty; otherwise page decoded data records.

    A progress cursor resumes at a global record ordinal, with catalog reconstructed.
    Paths must already have been approved by the host's workspace/artifact policy.
    """
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise OperationError("INVALID_ARGUMENT", "Invalid log page")
    if start_us is not None and end_us is not None and start_us > end_us:
        raise OperationError("INVALID_ARGUMENT", "Reversed log interval")
    deadline = time.monotonic() + BUDGET_S
    evidence = _validate(path, deadline)
    identity = evidence.pop("identity")
    resume = 0
    if cursor is not None:
        if not isinstance(cursor, dict) or cursor.get("sha256") != evidence["sha256"] or type(cursor.get("record_index")) is not int or cursor["record_index"] < 0:
            raise OperationError("INVALID_ARGUMENT", "Cursor does not identify this log")
        resume = cursor["record_index"]
    adapter = native.wpilog()
    entries, inventory, schemas, output = {}, {}, {}, []
    selected = set(keys or [])
    matching, index, limited, page_full = 0, -1, False, False
    reader = adapter.open(path)
    if not adapter.is_valid(reader):
        raise OperationError("LOG_FORMAT", "Native reader rejected WPILOG", partial=True)
    try:
        for index, record in enumerate(adapter.records(reader)):
            if time.monotonic() > deadline:
                limited = True
                break
            if adapter.is_start(record):
                data = adapter.get_start_data(record)
                item = {"entry_id": data.entry, "name": data.name, "type": data.type, "metadata": data.metadata,
                        "start_record_index": index, "finished": False, "sample_count": 0}
                entries[data.entry] = item
                inventory[(data.entry, index)] = item
            elif adapter.is_finish(record):
                if adapter.get_finish_entry(record) in entries:
                    entries.pop(adapter.get_finish_entry(record))["finished"] = True
            elif adapter.is_set_metadata(record):
                data = adapter.get_set_metadata_data(record)
                if data.entry in entries:
                    entries[data.entry]["metadata"] = data.metadata
            elif not adapter.is_control(record):
                item = entries.get(adapter.get_entry(record))
                if item is None:
                    raise ValueError("Data record has no active start record")
                item["sample_count"] += 1
                name, timestamp = item["name"], adapter.get_timestamp(record)
                if "/.schema/" in name:
                    schema_name = name.split("/.schema/", 1)[1]
                    if adapter.get_size(record) <= MAX_VALUE and (schema_name in schemas or len(schemas) < 256):
                        raw = adapter.get_raw(record)
                        if sum(map(len, schemas.values())) - len(schemas.get(schema_name, b"")) + len(raw) <= 4 * MAX_VALUE:
                            schemas[schema_name] = raw
                if not selected or name not in selected or not name.startswith(prefix) or index < resume:
                    continue
                if start_us is not None and timestamp < start_us or end_us is not None and timestamp > end_us:
                    continue
                matching += 1
                if matching <= offset:
                    continue
                if len(output) >= limit:
                    page_full = True
                    break
                output.append({"name": name, "type": item["type"], "metadata": item["metadata"],
                               "value": Decoder.decode(item["type"], adapter.get_raw(record), schemas),
                               "evidence": {"sha256": evidence["sha256"], "entry_id": adapter.get_entry(record),
                                            "record_index": index, "timestamp_us": timestamp}})
    except Exception as error:
        if isinstance(error, OperationError):
            raise
        raise OperationError("LOG_FORMAT", "Invalid WPILOG record semantics", partial=True, record_index=index) from error
    if _identity(path)[1] != identity:
        raise OperationError("LOG_FORMAT", "Log changed during read", partial=True)
    if not limited and not page_full and index + 1 != evidence["record_count"]:
        raise OperationError("LOG_FORMAT", "Native reader stopped before validated EOF", partial=True)
    catalog = sorted((v for v in inventory.values() if v["name"].startswith(prefix)), key=lambda v: (v["name"], v["start_record_index"]))
    return {**evidence, "records": output, "entries": [] if selected else catalog[offset:offset + limit],
            "offset": offset, "limit": limit, "limited": limited, "partial": limited or page_full,
            "next_cursor": {"sha256": evidence["sha256"], "record_index": index} if limited or page_full else None,
            "next_offset": offset + limit if not selected and len(catalog) > offset + limit else None,
            "clean_shutdown": None, "diagnostics": ["Structural validity does not establish clean shutdown or clock alignment."]}


def compare_logs(left, right, *, pairs, clock_confirmed=False, start_us=None, end_us=None):
    """Compare explicit pairs only with caller-confirmed common recorded clock/input.

    Host must derive clock_confirmed from run provenance, not untrusted assertions.
    No cross-log clock alignment is guessed from matching numeric timestamps.
    """
    if not pairs or len(pairs) > 32:
        raise OperationError("INVALID_ARGUMENT", "Specify 1–32 explicit comparison pairs")
    for pair in pairs:
        tolerance = pair.get("abs_tolerance")
        if not all(isinstance(pair.get(k), str) and pair[k] for k in ("left_key", "right_key", "unit")) or type(tolerance) not in (int, float) or not math.isfinite(tolerance) or tolerance < 0:
            raise OperationError("INVALID_ARGUMENT", "Each pair requires keys, unit and finite nonnegative absolute tolerance")
    if not clock_confirmed:
        raise OperationError("CLOCK_UNSYNCED", "Comparison requires verified same recorded clock and input provenance")
    deadline = time.monotonic() + BUDGET_S
    def collect(path, keys):
        records, cursor = [], None
        identity = None
        while True:
            if time.monotonic() >= deadline:
                raise OperationError("LOG_FORMAT", "Comparison exceeded time budget", partial=True)
            page = inspect_log(path, keys=keys, start_us=start_us, end_us=end_us, limit=200, cursor=cursor)
            identity = page["sha256"]
            records.extend(page["records"])
            if len(records) > 100000:
                raise OperationError("LOG_FORMAT", "Comparison exceeds bounded sample count; narrow interval", partial=True)
            cursor = page["next_cursor"]
            if cursor is None:
                return records, identity
    lrecords, lhash = collect(left, [p["left_key"] for p in pairs])
    rrecords, rhash = collect(right, [p["right_key"] for p in pairs])
    results = []
    for pair in pairs:
        ls = [r for r in lrecords if r["name"] == pair["left_key"]]
        rs = sorted((r for r in rrecords if r["name"] == pair["right_key"]), key=lambda r: (r["evidence"]["timestamp_us"], r["evidence"]["record_index"]))
        times = [r["evidence"]["timestamp_us"] for r in rs]
        errors, mismatches, matched, used, refs = [], 0, 0, set(), []
        for sample in ls:
            timestamp = sample["evidence"]["timestamp_us"]
            position = bisect.bisect_left(times, timestamp)
            candidates = [i for i in (position - 1, position) if 0 <= i < len(rs)]
            if not candidates:
                continue
            nearest = min(candidates, key=lambda i: (abs(times[i] - timestamp), times[i]))
            if abs(times[nearest] - timestamp) > 20000:
                continue
            a, b = sample["value"], rs[nearest]["value"]
            if isinstance(a, dict) or isinstance(b, dict):
                continue
            matched += 1
            used.add(nearest)
            numeric = type(a) in (int, float) and type(b) in (int, float) and math.isfinite(a) and math.isfinite(b)
            error = abs(a - b) if numeric else None
            if numeric:
                errors.append(error)
            else:
                mismatches += a != b
            if len(refs) < 50:
                refs.append({"left": sample["evidence"], "right": rs[nearest]["evidence"], "absolute_error": error})
        failed = mismatches > 0 or any(e > pair["abs_tolerance"] for e in errors)
        results.append({**pair, "count": matched, "numeric_count": len(errors),
                        "max_absolute_error": max(errors) if errors else None,
                        "rms_error": math.sqrt(sum(e * e for e in errors) / len(errors)) if errors else None,
                        "state_mismatch_count": mismatches, "unmatched_left": len(ls) - matched,
                        "unmatched_right": len(rs) - len(used), "references": refs,
                        "status": "failed" if failed else ("passed" if matched and matched == len(ls) and len(used) == len(rs) else "inconclusive")})
    return {"left_sha256": lhash, "right_sha256": rhash, "clock_basis": "verified_common_recorded_timestamp_us",
            "matching_tolerance_us": 20000, "pairs": results, "new_physics_claim": False}
