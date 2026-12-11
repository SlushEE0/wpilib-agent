"""Lazy, explicit adaptation between supported WPILib native binding generations.

This module is the only place that knows the naming differences between the
2026 and 2027 native Python bindings.  Callers use the stable methods below;
no native method is exposed dynamically.
"""
from __future__ import annotations

import functools
import importlib
import importlib.metadata
import pathlib

from .workspace import OperationError

# Exact supported binding generations.  The installed distribution version,
# not a failed operation, selects the generation.
SUPPORTED_GENERATIONS = {
    "2026.2.1": "2026",
    "2027.0.0a8": "2027",
}

# Every distribution that must agree with the selected generation.
GENERATION_DISTRIBUTIONS = {
    "2026": ("pyntcore", "robotpy-wpiutil", "robotpy-wpimath"),
    "2027": ("pyntcore", "robotpy-wpilog", "robotpy-wpiutil", "robotpy-wpimath"),
}

# Native distributions are installed separately from their Python wrappers.
# Their versions must match the wrapper generation too; otherwise the
# wrappers can import successfully while loading a different native library.
NATIVE_DISTRIBUTIONS = {
    "2026": ("robotpy-native-ntcore", "robotpy-native-wpiutil", "robotpy-native-wpimath"),
    "2027": ("robotpy-native-datalog", "robotpy-native-ntcore", "robotpy-native-wpiutil",
             "robotpy-native-wpimath"),
}

# Distribution metadata identifies module files without importing the module or
# its parent package.
MODULE_DISTRIBUTIONS = {
    "ntcore": ("pyntcore",),
    "wpilog": ("robotpy-wpilog",),
    "wpiutil.log": ("robotpy-wpiutil",),
    "wpimath": ("robotpy-wpimath",),
    "wpiutil.wpistruct": ("robotpy-wpiutil",),
}

ALL_DISTRIBUTIONS = tuple(sorted({
    *(name for names in GENERATION_DISTRIBUTIONS.values() for name in names),
    *(name for names in NATIVE_DISTRIBUTIONS.values() for name in names),
}))

# Modules imported by each generation.
GENERATION_MODULES = {
    "2026": ("ntcore", "wpiutil.log", "wpimath.geometry", "wpiutil.wpistruct"),
    "2027": ("ntcore", "wpilog", "wpimath", "wpiutil.wpistruct"),
}

# Alpha 8 accepts eight native POV hats; the public wire keeps twelve slots.
POV_LIMIT = {"2026": 12, "2027": 8}


def _distribution_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _distribution_has_module(distribution: str, module: str) -> bool:
    """Check installed distribution files without importing the module."""
    try:
        files = importlib.metadata.distribution(distribution).files or ()
    except importlib.metadata.PackageNotFoundError:
        return False
    parts = module.split(".")
    candidates = {
        pathlib.PurePosixPath(*parts, "__init__.py"),
        pathlib.PurePosixPath(*parts[:-1], parts[-1] + ".py"),
    }
    return any(pathlib.PurePosixPath(file.as_posix()) in candidates for file in files)


def _module_available(name: str) -> bool:
    distributions = MODULE_DISTRIBUTIONS.get(name)
    if distributions is None:
        return False
    return any(_distribution_has_module(distribution, name)
               for distribution in distributions)


def installed_distributions() -> dict:
    """Installed wrapper and native distribution versions, without importing."""
    return {name: _distribution_version(name) for name in ALL_DISTRIBUTIONS}


def binding_metadata() -> dict:
    """Side-effect-free metadata about the installed native bindings.

    The result describes what is installed, not what has been executed.  No
    native module is imported and no network or simulator resource is touched.
    """
    distributions = installed_distributions()
    pyntcore = distributions.get("pyntcore")
    generation = SUPPORTED_GENERATIONS.get(pyntcore)
    expected = {}
    for name in ALL_DISTRIBUTIONS:
        version = distributions.get(name)
        expected[name] = version
    imports = {}
    for module in ("ntcore", "wpilog", "wpiutil.log", "wpimath", "wpiutil.wpistruct"):
        imports[module] = {"available": _module_available(module), "error": None}
    mismatched = []
    if generation is not None:
        wanted = {name: next(v for v, g in SUPPORTED_GENERATIONS.items() if g == generation)
                  for name in GENERATION_DISTRIBUTIONS[generation]}
        for name, version in wanted.items():
            if distributions.get(name) != version:
                mismatched.append({"distribution": name, "installed": distributions.get(name),
                                   "required": version})
        for name in NATIVE_DISTRIBUTIONS[generation]:
            if distributions.get(name) != wanted["pyntcore"]:
                mismatched.append({"distribution": name,
                                   "installed": distributions.get(name),
                                   "required": wanted["pyntcore"]})
        # The logger moved out of wpiutil in 2027; a logger from the other
        # generation is a mixed extra and is never accepted.
        other = "robotpy-wpilog" if generation == "2026" else "wpiutil.log"
        if other == "robotpy-wpilog" and distributions.get("robotpy-wpilog") is not None:
            mismatched.append({"distribution": "robotpy-wpilog",
                               "installed": distributions.get("robotpy-wpilog"),
                               "required": None})
    return {
        "generation": generation,
        "supported": generation is not None,
        "distributions": expected,
        "imports": imports,
        "mismatched": mismatched,
        "consistent": generation is not None and not mismatched,
    }


def _selected_generation() -> str:
    metadata = binding_metadata()
    generation = metadata["generation"]
    if generation is None:
        raise OperationError(
            "RUNTIME_UNAVAILABLE",
            "Install one exact native runtime extra (pyntcore 2026.2.1 or 2027.0.0a8)",
            details={"installed": metadata["distributions"]})
    if not metadata["consistent"]:
        raise OperationError(
            "RUNTIME_UNAVAILABLE",
            "Installed native bindings do not match one exact generation",
            details={"mismatched": metadata["mismatched"],
                     "installed": metadata["distributions"]})
    return generation


def require_supported_bindings() -> str:
    """Fail before any simulator starts unless the native extra is exact."""
    return _selected_generation()


def pov_limit(generation: str | None = None) -> int:
    """Maximum explicit POV index accepted for the selected generation."""
    if generation is None:
        metadata = binding_metadata()
        generation = metadata["generation"]
    return POV_LIMIT.get(generation or "", 12)


class NTAdapter:
    """Stable subset of the NetworkTables API used by the agent."""

    def __init__(self, generation: str, module):
        self.generation = generation
        self.module = module
        self.alpha = generation == "2027"

    # -- instance lifecycle -------------------------------------------------
    def create_instance(self):
        return self.module.NetworkTableInstance.create()

    def destroy_instance(self, instance):
        self.module.NetworkTableInstance.destroy(instance)

    def set_server(self, instance, host, port):
        if self.alpha:
            instance.set_server(host, port)
        else:
            instance.setServer(host, port)

    def start_client(self, instance, identity):
        if self.alpha:
            instance.start_client(identity)
        else:
            instance.startClient4(identity)

    def stop_client(self, instance):
        if self.alpha:
            instance.stop_client()
        else:
            instance.stopClient()

    def start_server(self, instance, persist_filename, listen_address, port):
        if self.alpha:
            instance.start_server(persist_filename, listen_address, "", port)
        else:
            instance.startServer(persist_filename, listen_address, 1735, port)

    def stop_server(self, instance):
        if self.alpha:
            instance.stop_server()
        else:
            instance.stopServer()

    def is_connected(self, instance):
        return instance.is_connected() if self.alpha else instance.isConnected()

    def get_server_time_offset(self, instance):
        if self.alpha:
            return instance.get_server_time_offset()
        return instance.getServerTimeOffset()

    # -- topics and subscriptions -------------------------------------------
    def get_topic(self, instance, name):
        return instance.get_topic(name) if self.alpha else instance.getTopic(name)

    def get_string_topic(self, instance, name):
        return instance.get_string_topic(name) if self.alpha else instance.getStringTopic(name)

    def get_integer_topic(self, instance, name):
        return instance.get_integer_topic(name) if self.alpha else instance.getIntegerTopic(name)

    def subscribe(self, topic, default):
        return topic.subscribe(default)

    def generic_subscribe(self, topic, type_string, options):
        if self.alpha:
            return topic.generic_subscribe(type_string, options)
        return topic.genericSubscribe(type_string, options)

    def pub_sub_options(self, **kwargs):
        translated = {}
        for key, value in kwargs.items():
            if self.alpha:
                translated[{"sendAll": "send_all", "keepDuplicates": "keep_duplicates",
                            "pollStorage": "poll_storage", "topicsOnly": "topics_only",
                            "periodic": "periodic"}.get(key, key)] = value
            else:
                translated[key] = value
        return self.module.PubSubOptions(**translated)

    def multi_subscriber(self, instance, prefixes, options):
        return self.module.MultiSubscriber(instance, prefixes, options)

    # -- listener poller ----------------------------------------------------
    def add_listener(self, poller, subscriber, mask):
        if self.alpha:
            return poller.add_listener(subscriber, mask)
        return poller.addListener(subscriber, mask)

    def add_connection_listener(self, poller, enabled):
        if self.alpha:
            return poller.add_connection_listener(enabled)
        return poller.addConnectionListener(enabled)

    def add_time_sync_listener(self, poller, enabled):
        if self.alpha:
            return poller.add_time_sync_listener(enabled)
        return poller.addTimeSyncListener(enabled)

    def read_queue(self, poller):
        return poller.read_queue() if self.alpha else poller.readQueue()

    def flags(self):
        event = self.module.EventFlags
        if self.alpha:
            return {"topic": event.TOPIC, "immediate": event.IMMEDIATE,
                    "connection": event.CONNECTION, "time_sync": event.TIME_SYNC,
                    "unpublish": event.UNPUBLISH}
        return {"topic": event.kTopic, "immediate": event.kImmediate,
                "connection": event.kConnection, "time_sync": event.kTimeSync,
                "unpublish": event.kUnpublish}

    # -- values and events ---------------------------------------------------
    def value_is_valid(self, value):
        return value.is_valid() if self.alpha else value.isValid()

    def value_raw(self, value):
        return value.value()

    def value_size(self, value):
        return value.size()

    def time_to_us(self, value):
        """Normalize native timestamps to the stable microsecond wire shape."""
        return value // 1000 if self.alpha else value

    def value_time(self, value):
        return self.time_to_us(value.time())

    def value_server_time(self, value):
        return self.time_to_us(value.server_time())

    def time_sync(self, data):
        offset = getattr(data, "server_time_offset", None) if self.alpha else getattr(data, "serverTimeOffset", None)
        rtt = getattr(data, "rtt2", None)
        valid = getattr(data, "valid", False)
        return (self.time_to_us(offset) if offset is not None else None,
                self.time_to_us(rtt) if rtt is not None else None, valid)

    def native_now(self):
        from ntcore._ntcore import _now
        return self.time_to_us(_now())


class WpilogAdapter:
    """Stable subset of the WPILOG reader API used by the agent."""

    def __init__(self, generation: str, module):
        self.generation = generation
        self.module = module
        self.alpha = generation == "2027"

    def open(self, path):
        return self.module.DataLogReader(str(path))

    def is_valid(self, reader):
        return reader.is_valid() if self.alpha else reader.isValid()

    def records(self, reader):
        return iter(reader)

    def is_start(self, record):
        return record.is_start() if self.alpha else record.isStart()

    def is_finish(self, record):
        return record.is_finish() if self.alpha else record.isFinish()

    def is_set_metadata(self, record):
        return record.is_set_metadata() if self.alpha else record.isSetMetadata()

    def is_control(self, record):
        return record.is_control() if self.alpha else record.isControl()

    def get_entry(self, record):
        return record.get_entry() if self.alpha else record.getEntry()

    def get_finish_entry(self, record):
        return record.get_finish_entry() if self.alpha else record.getFinishEntry()

    def get_timestamp(self, record):
        timestamp = record.get_timestamp() if self.alpha else record.getTimestamp()
        return timestamp // 1000 if self.alpha else timestamp

    def get_raw(self, record):
        return record.get_raw() if self.alpha else record.getRaw()

    def get_size(self, record):
        return record.get_size() if self.alpha else record.getSize()

    def get_string(self, record):
        return record.get_string() if self.alpha else record.getString()

    def get_string_array(self, record):
        return record.get_string_array() if self.alpha else record.getStringArray()

    def get_double(self, record):
        return record.get_double() if self.alpha else record.getDouble()

    def get_start_data(self, record):
        return record.get_start_data() if self.alpha else record.getStartData()

    def get_set_metadata_data(self, record):
        return record.get_set_metadata_data() if self.alpha else record.getSetMetadataData()

    # -- writers ------------------------------------------------------------
    def create_writer(self, path):
        module = self.module if self.alpha else importlib.import_module("wpiutil")
        return module.DataLogWriter(str(path))

    def _writer_timestamp(self, timestamp):
        return timestamp * 1000 if self.alpha else timestamp

    def writer_start(self, writer, name, type_string, metadata, timestamp):
        return writer.start(name, type_string, metadata, self._writer_timestamp(timestamp))

    def writer_append_double(self, writer, entry, value, timestamp):
        if self.alpha:
            writer.append_double(entry, value, self._writer_timestamp(timestamp))
        else:
            writer.appendDouble(entry, value, timestamp)

    def writer_append_string(self, writer, entry, value, timestamp):
        if self.alpha:
            writer.append_string(entry, value, self._writer_timestamp(timestamp))
        else:
            writer.appendString(entry, value, timestamp)

    def writer_append_raw(self, writer, entry, value, timestamp):
        if self.alpha:
            writer.append_raw(entry, value, self._writer_timestamp(timestamp))
        else:
            writer.appendRaw(entry, value, timestamp)

    def close_writer(self, writer):
        writer.stop()


class StructAdapter:
    """Stable subset of the WPIStruct and geometry API used by the agent."""

    def __init__(self, generation: str, wpimath, wpistruct):
        self.generation = generation
        self.wpimath = wpimath
        self.wpistruct = wpistruct
        self.alpha = generation == "2027"

    def geometry_class(self, name):
        if self.alpha:
            return getattr(self.wpimath, name, None)
        return getattr(self.wpimath, name, None)

    def type_name(self, cls):
        if self.alpha:
            return self.wpistruct.get_type_name(cls)
        return self.wpistruct.getTypeName(cls)

    def schema(self, cls):
        if self.alpha:
            return self.wpistruct.get_schema(cls)
        return self.wpistruct.getSchema(cls)

    def for_each_nested(self, cls, callback):
        if self.alpha:
            return self.wpistruct.for_each_nested(cls, callback)
        return self.wpistruct.forEachNested(cls, callback)

    def size(self, cls):
        if self.alpha:
            return self.wpistruct.get_size(cls)
        return self.wpistruct.getSize(cls)

    def unpack(self, cls, raw):
        return self.wpistruct.unpack(cls, raw)

    @staticmethod
    def _coordinate(obj, name):
        value = getattr(obj, name, None)
        if value is None:
            value = getattr(obj, name.upper(), None)
        return value() if callable(value) else value

    def geometry_json(self, name, obj):
        if name == "Rotation2d":
            return {"radians": obj.radians()}
        result = {"x": self._coordinate(obj, "x"), "y": self._coordinate(obj, "y")}
        if name == "Pose2d":
            result["rotation"] = {"radians": obj.rotation().radians()}
        if name == "Pose3d":
            result["z"] = self._coordinate(obj, "z")
            rotation = obj.rotation()
            quaternion = rotation.get_quaternion() if self.alpha else rotation.getQuaternion()
            result["rotation"] = {"quaternion": {
                "w": self._coordinate(quaternion, "w"), "x": self._coordinate(quaternion, "x"),
                "y": self._coordinate(quaternion, "y"), "z": self._coordinate(quaternion, "z")}}
        return result


@functools.lru_cache(maxsize=1)
def ntcore() -> NTAdapter:
    generation = _selected_generation()
    module = importlib.import_module("ntcore")
    return NTAdapter(generation, module)


@functools.lru_cache(maxsize=1)
def wpilog() -> WpilogAdapter:
    generation = _selected_generation()
    module = importlib.import_module("wpilog" if generation == "2027" else "wpiutil.log")
    return WpilogAdapter(generation, module)


@functools.lru_cache(maxsize=1)
def structs() -> StructAdapter:
    generation = _selected_generation()
    if generation == "2027":
        wpimath = importlib.import_module("wpimath")
    else:
        wpimath = importlib.import_module("wpimath.geometry")
    wpistruct = importlib.import_module("wpiutil.wpistruct")
    return StructAdapter(generation, wpimath, wpistruct)
