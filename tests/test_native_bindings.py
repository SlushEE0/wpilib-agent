import asyncio
import importlib.metadata
import socket
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock


from wpilib_agent import native
from wpilib_agent.logs import Decoder, inspect_log
from wpilib_agent.telemetry import Observer, _schema_key, _struct_units


class NativeMetadataTests(unittest.TestCase):
    @staticmethod
    def _versions(generation, *, missing=(), native_version=None):
        wrapper_version = {
            "2026": "2026.2.1",
            "2027": "2027.0.0a8",
        }[generation]
        installed = {
            "pyntcore": wrapper_version,
            "robotpy-wpiutil": wrapper_version,
            "robotpy-wpimath": wrapper_version,
            "robotpy-native-ntcore": native_version or wrapper_version,
            "robotpy-native-wpiutil": native_version or wrapper_version,
            "robotpy-native-wpimath": native_version or wrapper_version,
        }
        if generation == "2027":
            installed["robotpy-wpilog"] = wrapper_version
            installed["robotpy-native-datalog"] = native_version or wrapper_version
        for name in missing:
            installed.pop(name, None)
        return installed

    def _metadata(self, generation, *, missing=(), native_version=None):
        installed = self._versions(generation, missing=missing,
                                   native_version=native_version)

        def version(name):
            if name not in installed:
                raise importlib.metadata.PackageNotFoundError(name)
            return installed[name]

        with mock.patch.object(native.importlib.metadata, "version",
                               side_effect=version):
            with mock.patch.object(native.importlib.metadata, "distribution",
                                   side_effect=importlib.metadata.PackageNotFoundError):
                return native.binding_metadata()

    def test_metadata_does_not_import_native_modules(self):
        with mock.patch.object(native.importlib, "import_module",
                               side_effect=AssertionError("native module imported")):
            metadata = self._metadata("2027")
        self.assertEqual(metadata["generation"], "2027")

    def test_alpha_requires_matching_native_distribution_versions(self):
        metadata = self._metadata("2027", missing=("robotpy-native-ntcore",))
        self.assertFalse(metadata["consistent"])
        self.assertIn(
            {"distribution": "robotpy-native-ntcore", "installed": None,
             "required": "2027.0.0a8"},
            metadata["mismatched"],
        )

    def test_alpha_rejects_mixed_native_distribution_version(self):
        metadata = self._metadata("2027", native_version="2026.2.1")
        self.assertFalse(metadata["consistent"])
        self.assertIn(
            {"distribution": "robotpy-native-wpiutil", "installed": "2026.2.1",
             "required": "2027.0.0a8"},
            metadata["mismatched"],
        )

    def test_2026_generation_remains_supported(self):
        metadata = self._metadata("2026")
        self.assertEqual(metadata["generation"], "2026")
        self.assertTrue(metadata["consistent"])
        self.assertIsNone(metadata["distributions"]["robotpy-wpilog"])

class SchemaKeyTests(unittest.TestCase):
    def test_root_and_namespaced_schema_topics(self):
        self.assertEqual(_schema_key('/.schema/struct:ChassisVelocities'), 'struct:ChassisVelocities')
        self.assertEqual(_schema_key('/AdvantageKit/.schema/struct:ChassisVelocities'),
                         'struct:ChassisVelocities')
        self.assertEqual(_schema_key('/RealOutputs/.schema/proto:Foo'), 'proto:Foo')
        self.assertEqual(_schema_key('/.schema/proto:google/protobuf/type.proto'),
                         'proto:google/protobuf/type.proto')

    def test_non_schema_topics_are_ignored(self):
        for name in ('/.schema/', '/.schema/struct:a/b', '/AdvantageKit/Timestamp', ''):
            self.assertIsNone(_schema_key(name), name)


class ChassisDecoderTests(unittest.TestCase):
    SCHEMA = {'struct:ChassisVelocities': b'double vx;double vy;double omega'}

    def test_namespaced_schema_key_decodes(self):
        value = Decoder.decode('struct:ChassisVelocities', struct.pack('<ddd', 1.5, -2.0, .25),
                               dict(self.SCHEMA))
        self.assertEqual(value, {'vx': 1.5, 'vy': -2.0, 'omega': .25})

    def test_nonfinite_component_is_normalized_not_discarded(self):
        value = Decoder.decode('struct:ChassisVelocities',
                               struct.pack('<ddd', 1.5, float('nan'), float('inf')), dict(self.SCHEMA))
        self.assertEqual(value['vx'], 1.5)
        self.assertEqual(value['vy'], {'special_value': 'NaN'})
        self.assertEqual(value['omega'], {'special_value': 'Infinity'})

    def test_wrong_schema_stays_opaque(self):
        value = Decoder.decode('struct:ChassisVelocities', struct.pack('<ddd', 1., 2., 3.),
                               {'struct:ChassisVelocities': b'double x;double y;double omega'})
        self.assertEqual(value['diagnostic'], 'SCHEMA_UNSUPPORTED')

    def test_extra_schema_does_not_block_decoding(self):
        value = Decoder.decode('struct:ChassisVelocities', struct.pack('<ddd', 1., 2., 3.),
                               {'struct:ChassisVelocities': b'double vx;double vy;double omega',
                                'struct:Other': b'double x;double y;double z'})
        self.assertEqual(value, {'vx': 1., 'vy': 2., 'omega': 3.})

    def test_units_require_exact_schema(self):
        exact = {'struct:ChassisVelocities': b'double vx;double vy;double omega'}
        self.assertEqual(_struct_units('struct:ChassisVelocities', exact),
                         {'vx': 'm/s', 'vy': 'm/s', 'omega': 'rad/s'})
        self.assertIsNone(_struct_units('struct:ChassisVelocities', {}))
        self.assertIsNone(_struct_units('struct:ChassisVelocities',
                                        {'struct:ChassisVelocities': b'double x;double y;double z'}))
        self.assertIsNone(_struct_units('struct:Pose2d', exact))


def _schema_observer(sources, catalog):
    observer = Observer.__new__(Observer)
    observer._schema_sources = dict(sources)
    observer._catalog = catalog
    return observer


class SchemaResolutionTests(unittest.TestCase):
    VALID = b'double vx;double vy;double omega'
    OTHER = b'double x;double y;double z'

    def test_namespace_prefers_most_specific_then_root(self):
        catalog = {'/AdvantageKit/.schema/struct:A': {'generation': 1, 'removed': False},
                   '/.schema/struct:A': {'generation': 1, 'removed': False}}
        observer = _schema_observer({
            '/AdvantageKit/.schema/struct:A': ('struct:A', 1, self.OTHER),
            '/.schema/struct:A': ('struct:A', 1, self.VALID)}, catalog)
        self.assertEqual(observer._schema_map('/AdvantageKit/RealOutputs/Drive/RequestedSpeeds'),
                         {'struct:A': self.OTHER})
        self.assertEqual(observer._schema_map('/Other/Value'), {'struct:A': self.VALID})

    def test_conflicting_removed_and_stale_sources_are_excluded(self):
        base = '/AdvantageKit/.schema/struct:A'
        clash = '/AdvantageKit/RealOutputs/.schema/struct:A'
        catalog = {base: {'generation': 1, 'removed': False},
                   clash: {'generation': 1, 'removed': False}}
        path = '/AdvantageKit/RealOutputs/Drive/RequestedSpeeds'
        observer = _schema_observer({base: ('struct:A', 1, self.VALID)}, catalog)
        self.assertEqual(observer._schema_map(path), {'struct:A': self.VALID})
        observer._schema_sources[clash] = ('struct:A', 1, self.OTHER)
        self.assertEqual(observer._schema_map(path), {})
        catalog[clash]['removed'] = True
        self.assertEqual(observer._schema_map(path), {'struct:A': self.VALID})
        catalog[base]['generation'] = 2
        self.assertEqual(observer._schema_map(path), {})
        self.assertEqual(observer._schema_map('/Other/Value'), {})


def _loopback_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class NativeBindingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        metadata = native.binding_metadata()
        if not metadata["consistent"]:
            self.skipTest("an exact native binding generation is not installed")
        self.generation = native.require_supported_bindings()
        self.nt = native.ntcore()
        self.log = native.wpilog()
        self.assertTrue(metadata["supported"])
        self.assertEqual(self.nt.generation, self.generation)
        self.assertEqual(self.log.generation, self.generation)

    async def test_typed_loopback_observation(self):
        port = _loopback_port()
        server = self.nt.create_instance()
        self.nt.start_server(server, "", "127.0.0.1", port)
        speed = self.nt.get_integer_topic(server, "/agent/native/speed").publish()
        label = self.nt.get_string_topic(server, "/agent/native/label").publish()
        observer = Observer("127.0.0.1", port)
        try:
            speed.set(42)
            label.set("typed-loopback")
            values = None
            async with asyncio.timeout(5):
                while values is None:
                    values = await observer.get(["/agent/native/speed", "/agent/native/label"])
                    if any(row["state"] != "fresh" for row in values["values"]):
                        values = None
                        await asyncio.sleep(0.02)
            self.assertGreaterEqual(values["connection_generation"], 1)
            decoded = {row["topic"]: row for row in values["values"]}
            self.assertEqual(decoded["/agent/native/speed"]["sample"]["value"], 42)
            self.assertEqual(decoded["/agent/native/label"]["sample"]["value"], "typed-loopback")
            for row in decoded.values():
                self.assertEqual(row["state"], "fresh")
                self.assertTrue(row["connected"])
                self.assertIn("receive_us", row["sample"])
        finally:
            await observer.close()
            speed.close()
            label.close()
            self.nt.stop_server(server)
            self.nt.destroy_instance(server)

    def test_wpilog_decode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "native.wpilog"
            writer = self.log.create_writer(path)
            timestamp = 1_000_000
            schema_entry = self.log.writer_start(
                writer, "/.schema/struct:ChassisVelocities", "string", "", timestamp)
            self.log.writer_append_string(
                writer, schema_entry, "double vx;double vy;double omega", timestamp + 1)
            speed_entry = self.log.writer_start(
                writer, "/agent/native/speed", "double", "", timestamp + 2)
            self.log.writer_append_double(writer, speed_entry, 1.25, timestamp + 3)
            chassis_entry = self.log.writer_start(
                writer, "/agent/native/chassis", "struct:ChassisVelocities", "", timestamp + 4)
            self.log.writer_append_raw(
                writer, chassis_entry, struct.pack("<ddd", 1.5, -2.0, 0.25), timestamp + 5)
            self.log.close_writer(writer)

            result = inspect_log(path, keys=["/agent/native/speed", "/agent/native/chassis"])
            self.assertTrue(result["valid"])
            self.assertFalse(result["partial"])
            records = {record["name"]: record for record in result["records"]}
            self.assertEqual(records["/agent/native/speed"]["value"], 1.25)
            self.assertEqual(records["/agent/native/chassis"]["value"],
                             {"vx": 1.5, "vy": -2.0, "omega": 0.25})


if __name__ == "__main__":
    unittest.main()