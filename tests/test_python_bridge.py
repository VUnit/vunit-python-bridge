# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2014-2026, Lars Asplund lars.anders.asplund@gmail.com

"""
Test the vunit-python-bridge package (src/vunit_python_bridge)

These tests must never invoke an HDL simulator. Compiling the small C bridge
library with the system C compiler, and reading/writing files, is fine.
"""

import importlib.util
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from glob import glob
from pathlib import Path
from unittest import mock

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # A dependency of VUnit before Python 3.11

from vunit.sim_if.factory import SimulatorFactory

import vunit_python_bridge
from vunit_python_bridge import bridge as bridge_setup, file_base, native_library, simulator_hooks

PACKAGE_ROOT = Path(vunit_python_bridge.__file__).parent.resolve()
MANIFEST = PACKAGE_ROOT / "vunit_pkg.toml"


def setUpModule():  # pylint: disable=invalid-name
    """
    Build the bridge libraries in a temporary directory, not in the cache of the user.
    """
    library_dir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
    unittest.addModuleCleanup(library_dir.cleanup)
    environment = mock.patch.dict(os.environ, {native_library.LIBRARY_DIR_VARIABLE: library_dir.name})
    environment.start()
    unittest.addModuleCleanup(environment.stop)


@contextmanager
def create_tempdir():
    """
    A temporary directory as a Path.
    """
    with tempfile.TemporaryDirectory() as name:
        yield Path(name).resolve()


# The complete VHPIDIRECT contract between python_bridge_pkg.vhd.in and
# native/*.c. The generated VHDL and the built library must agree on it
# exactly: nothing else may be exported.
EXPECTED_EXPORTS = (
    "vpy_setup",
    "vpy_cleanup",
    "vpy_buffer_clear",
    "vpy_buffer_append",
    "vpy_begin",
    "vpy_execute",
    "vpy_eval",
    "vpy_push_array",
    "vpy_array_write",
    "vpy_stage",
    "vpy_result_integer",
    "vpy_result_real",
    "vpy_result_meta",
    "vpy_result_read_string",
    "vpy_result_read_integers",
    "vpy_result_read_reals",
    "vpy_error_length",
    "vpy_error_read",
)


def _write_run_script(path: Path) -> Path:
    """
    A stub run script; its directory is put on sys.path by the runtime.
    """
    path.write_text("# run script stub\n", encoding="utf-8")
    return path


class _FakeLibrary:
    """
    The Library object of the package, as seen through the package context.
    """

    def __init__(self, name="python_bridge"):
        self.name = name


class _FakeContext:
    """
    A stand-in for vunit.package_context.PackageContext.
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, simulator_class, output_path, run_script_path, simulator_prefix=None, simulator_backend=None
    ):
        self.simulator_class = simulator_class
        self.output_path = output_path
        self.run_script_path = run_script_path
        self.simulator_prefix = simulator_prefix
        self.simulator_backend = simulator_backend
        self.library = _FakeLibrary()
        self.added_files = []
        self.hooks = {}

    @property
    def simulator_name(self):
        return None if self.simulator_class is None else self.simulator_class.name

    def add_source_files(self, library_name, pattern, vhdl_standard=None):
        self.added_files += [(library_name, Path(item)) for item in pattern]

    def register_simulator_hooks(
        self, simulator_name, *, elab_flags=None, run_flags=None, process_flags=None, run_env=None
    ):
        self.hooks[simulator_name] = dict(
            elab_flags=elab_flags, run_flags=run_flags, process_flags=process_flags, run_env=run_env
        )


class TestManifest(unittest.TestCase):
    """
    vunit_pkg.toml: what VUnit reads before the setup function is called.
    """

    def setUp(self):
        with MANIFEST.open("rb") as fptr:
            self.package = tomllib.load(fptr)["package"]

    def test_library_is_python_bridge(self):
        self.assertEqual(self.package["library"], "python_bridge")

    def test_setup_points_at_the_setup_function(self):
        self.assertEqual(self.package["setup"], "vunit_python_bridge:setup")
        module_name, function_name = self.package["setup"].split(":")
        self.assertEqual(module_name, vunit_python_bridge.__name__)
        self.assertIs(getattr(vunit_python_bridge, function_name), vunit_python_bridge.setup)

    def test_requires_vhdl_2008_and_the_vunit_of_pyproject(self):
        with (Path(__file__).parents[1] / "pyproject.toml").open("rb") as fptr:
            dependencies = tomllib.load(fptr)["project"]["dependencies"]
        vunit = next(item for item in dependencies if item.startswith("vunit_hdl>="))
        self.assertEqual(
            self.package["requires"], f'vunit >= "{vunit.removeprefix("vunit_hdl>=")}" and vhdl >= "2008"'
        )

    def test_sources_are_the_simulator_independent_vhdl(self):
        includes = [item for source in self.package["sources"] for item in source["include"]]
        self.assertEqual(
            sorted(includes),
            ["hdl/src/python_context.vhd", "hdl/src/python_object_pkg.vhd", "hdl/src/python_pkg.vhd"],
        )
        for include in includes:
            self.assertTrue((PACKAGE_ROOT / include).is_file(), include)

    def test_the_simulator_dependent_vhdl_is_not_listed(self):
        includes = [item for source in self.package["sources"] for item in source["include"]]
        self.assertNotIn("hdl/src/python_ffi_pkg_bridge.vhd", includes)


class TestIntegerWidth(unittest.TestCase):
    """
    The integer results with the width of VHDL integer: 32 bits, or 64 bits as for NVC with
    VHDL-2019, when a value crosses the 32-bit foreign interface as two halves.
    """

    def setUp(self):
        from vunit_python_bridge import runtime  # pylint: disable=import-outside-toplevel

        self.runtime = runtime
        # The conversions do not need the session state that __init__ sets up
        self.converter = runtime.Runtime.__new__(runtime.Runtime)

    def convert(self, kind, value, width):
        self.converter._result = value  # pylint: disable=protected-access
        self.converter._array_meta = {}  # pylint: disable=protected-access
        return self.converter.convert_result(kind, width)

    @staticmethod
    def from_halves(low, high):
        return high * 2**32 + (low & 0xFFFFFFFF)

    def test_halves_are_signed_int32_and_give_the_value_back(self):
        for value in (0, 1, -1, 2**31 - 1, -(2**31), 2**31, 2**32 + 5, -(2**40) - 1, 2**63 - 1, -(2**63)):
            low, high = self.runtime.Runtime._integer_halves(value)  # pylint: disable=protected-access
            self.assertTrue(-(2**31) <= low < 2**31 and -(2**31) <= high < 2**31, value)
            self.assertEqual(self.from_halves(low, high), value)

    def test_a_32_bit_integer_result_is_unchanged(self):
        for width in (-1, 32):
            self.assertEqual(self.convert(self.runtime.KIND_INTEGER, -5, width), (-5, 0.0, b"", ()))

    def test_a_64_bit_integer_result_has_the_high_half_as_metadata(self):
        integer, _, _, meta = self.convert(self.runtime.KIND_INTEGER, -(2**40) - 1, 64)
        self.assertEqual(self.from_halves(integer, meta[0]), -(2**40) - 1)

    def test_the_range_follows_the_width(self):
        with self.assertRaisesRegex(OverflowError, r"\(-2147483648 to 2147483647\)"):
            self.convert(self.runtime.KIND_INTEGER, 2**31, 32)
        self.convert(self.runtime.KIND_INTEGER, 2**63 - 1, 64)
        with self.assertRaisesRegex(OverflowError, r"\(-9223372036854775808 to 9223372036854775807\)"):
            self.convert(self.runtime.KIND_INTEGER, 2**63, 64)

    def test_a_64_bit_integer_vector_is_pairs_of_halves(self):
        values = [2**63 - 1, -1, -(2**63)]
        _, _, data, meta = self.convert(self.runtime.KIND_INTEGER_VECTOR, values, 64)
        halves = struct.unpack(f"={2 * len(values)}i", data)
        self.assertEqual(meta, (3,))
        self.assertEqual([self.from_halves(*halves[i : i + 2]) for i in range(0, len(halves), 2)], values)

    def test_a_dict_integer_is_32_bits_with_a_64_bit_integer(self):
        self.convert(self.runtime.KIND_DICT, {"a": [2**40]}, 64)
        with self.assertRaisesRegex(OverflowError, "which VUnit stores in 32 bits"):
            self.convert(self.runtime.KIND_DICT, {"a": 2**40}, 64)

    def test_an_unknown_width_is_an_internal_error(self):
        with self.assertRaisesRegex(RuntimeError, "Internal error"):
            self.convert(self.runtime.KIND_INTEGER, 1, 16)


class TestObjectCreation(unittest.TestCase):
    """
    __vunit__.instantiate_as_obj, which creates the object of a python_object_t in its session.
    """

    def setUp(self):
        from vunit_python_bridge import runtime  # pylint: disable=import-outside-toplevel

        self.namespace = {}
        self.handle = runtime.BridgeHandle(mock.Mock(namespace=self.namespace))

    def test_binds_an_instance_of_a_class_of_a_module_to_self(self):
        self.handle.instantiate_as_obj("collections.OrderedDict", a=1)
        self.assertEqual(self.namespace["obj"], {"a": 1})

    def test_a_dotted_name_can_name_a_class_in_a_class(self):
        module = types.ModuleType("models_under_test")
        module.Outer = type("Outer", (), {"Inner": type("Inner", (), {})})
        with mock.patch.dict(sys.modules, {"models_under_test": module}):
            self.handle.instantiate_as_obj("models_under_test.Outer.Inner")
        self.assertIsInstance(self.namespace["obj"], module.Outer.Inner)

    def test_a_bare_name_is_a_class_of_the_default_session(self):
        class Model:  # pylint: disable=too-few-public-methods
            pass

        with mock.patch.dict("__main__.__dict__", {"Model": Model}):
            self.handle.instantiate_as_obj("Model")
        self.assertIsInstance(self.namespace["obj"], Model)

    def test_a_name_imported_in_the_default_session_is_followed(self):
        module = types.ModuleType("real_module_name")
        module.Model = type("Model", (), {})
        # Like "import real_module_name as alias" in the default session
        with mock.patch.dict("__main__.__dict__", {"alias": module}):
            self.handle.instantiate_as_obj("alias.Model")
        self.assertIsInstance(self.namespace["obj"], module.Model)

    def test_a_missing_bare_name_is_reported_as_not_found(self):
        with self.assertRaisesRegex(ImportError, "No class named 'NoSuchModel': neither defined in the default"):
            self.handle.instantiate_as_obj("NoSuchModel")

    def test_a_missing_class_of_a_module_names_the_module(self):
        with self.assertRaisesRegex(ImportError, "'json.JSONDecoderr': json has no attribute 'JSONDecoderr'"):
            self.handle.instantiate_as_obj("json.JSONDecoderr")

    def test_a_name_that_is_not_a_class_is_reported(self):
        with self.assertRaisesRegex(TypeError, "'os.getcwd' is not a class but a builtin_function_or_method"):
            self.handle.instantiate_as_obj("os.getcwd")

    def test_a_failing_import_inside_the_module_is_not_hidden(self):
        with create_tempdir() as tempdir:
            (tempdir / "broken_model.py").write_text("import no_such_dependency\n", encoding="utf-8")
            with mock.patch.object(sys, "path", [str(tempdir)] + sys.path):
                with self.assertRaisesRegex(ModuleNotFoundError, "No module named 'no_such_dependency'"):
                    self.handle.instantiate_as_obj("broken_model.Model")

    def test_an_object_that_cannot_be_created_tells_why_when_used(self):
        with self.assertRaises(ImportError):
            self.handle.instantiate_as_obj("no_such_module.Model", 1)
        with self.assertRaisesRegex(
            RuntimeError,
            "The no_such_module.Model object could not be created: ImportError: No class named 'no_such_module.Model'",
        ):
            self.namespace["obj"].step()
        with self.assertRaisesRegex(RuntimeError, "could not be created"):
            self.namespace["obj"].trace = True


class TestGeneratedPackages(unittest.TestCase):
    """
    The generated VHDL packages are those the generator gives for the templates.
    """

    def test_generated_packages_are_up_to_date(self):
        generator_path = PACKAGE_ROOT / "hdl" / "tools" / "generate_python_pkg.py"
        spec = importlib.util.spec_from_file_location("generate_python_pkg", generator_path)
        generator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(generator)
        for name, text in (
            ("python_pkg.vhd", generator.generate_package()),
            ("python_object_pkg.vhd", generator.generate_object_package()),
        ):
            self.assertEqual((generator.SRC_PATH / name).read_text(encoding="utf-8"), text, f"regenerate {name}")


class TestBuiltinSimulators(unittest.TestCase):
    """
    The table of the built-in simulators. VUnit only says which simulator was selected, so the
    package has to know the foreign language interface of each of them.
    """

    def test_every_supported_simulator_has_its_interface(self):
        self.assertEqual(
            bridge_setup.BUILTIN_SIMULATORS,
            {
                "nvc": "VHPIDIRECT",
                "ghdl": "VHPIDIRECT_GHDL",
                "modelsim": "FLI",
                "rivierapro": "VHPI",
            },
        )

    def test_the_message_names_every_simulator(self):
        with self.assertRaisesRegex(RuntimeError, "nvc, ghdl, modelsim, rivierapro, or a simulator"):
            bridge_setup.select_simulator(bridge_setup.bridge_simulators(), "xsim")


class TestPackageSetup(unittest.TestCase):
    """
    vunit_python_bridge.setup(context): the foreign language interface of the selected
    simulator is added on top of the sources of vunit_pkg.toml, with bridge.setup()
    stubbed so no compilation happens here.
    """

    def setUp(self):
        self.tempdir_cm = create_tempdir()
        self.tempdir = self.tempdir_cm.__enter__()
        self.addCleanup(self.tempdir_cm.__exit__, None, None, None)
        self.run_script = _write_run_script(self.tempdir / "run.py")

    def _context(self, simulator_class, prefix="/sim/bin", backend=None):
        return _FakeContext(simulator_class, self.tempdir / "out", self.run_script, prefix, backend)

    @staticmethod
    def _simulator(name):
        """
        A simulator interface class as the setup function sees it, that is by name.
        """
        return types.SimpleNamespace(name=name)

    def _added_names(self, context):
        return {path.name for _, path in context.added_files}

    def test_rejects_simulator_class_none(self):
        with self.assertRaisesRegex(RuntimeError, "no simulator was found"):
            vunit_python_bridge.setup(self._context(None))

    def test_rejects_unsupported_simulator(self):
        context = self._context(self._simulator("some_simulator"))
        with self.assertRaisesRegex(RuntimeError, "which some_simulator does not") as ctx:
            vunit_python_bridge.setup(context)
        # The message names the simulators and what a simulator package has to define.
        self.assertIn(", ".join(bridge_setup.BUILTIN_SIMULATORS), str(ctx.exception))
        self.assertIn("foreign_language_interface", str(ctx.exception))
        self.assertIn("native_library_hooks(library_file)", str(ctx.exception))

    def _fake_bridge(self):
        return bridge_setup.PythonBridge(
            library_file=Path("/fake/cache/libvunit_python_bridge.so"),
            config_file=Path("/fake/out/python_bridge/vunit_python_bridge.cfg"),
            vhdl_files=[
                Path("/fake/out/python_bridge/vhdl/python_bridge_pkg.vhd"),
                bridge_setup.VHDL_SOURCE_PATH / "python_ffi_pkg_bridge.vhd",
            ],
        )

    def _check_bridge_files_added(self, simulator, backend=None, interface=None):
        """
        The generated bridge files are added for a simulator.
        """
        context = self._context(simulator, backend=backend)
        fake_bridge = self._fake_bridge()
        with mock.patch("vunit_python_bridge.bridge.setup", return_value=fake_bridge) as setup_mock:
            vunit_python_bridge.setup(context)

        # The bridge must be handed the output path, the run script path (whose directory
        # the runtime puts on sys.path, like python does for a run script) and the
        # simulator as the context knows it: its name, prefix and backend.
        setup_mock.assert_called_once_with(
            context.output_path,
            context.run_script_path,
            simulator.name,
            context.simulator_prefix,
            context.simulator_backend,
            bridge_setup.BUILTIN_SIMULATORS[simulator.name] if interface is None else interface,
        )

        for expected in fake_bridge.vhdl_files:
            self.assertIn(("python_bridge", expected), context.added_files)
        return context

    def test_vhpidirect_adds_the_bridge_files(self):
        self._check_bridge_files_added(self._simulator("nvc"))
        self._check_bridge_files_added(self._simulator("ghdl"), backend="mcode")

    def test_fli_adds_the_bridge_files(self):
        # Questa/ModelSim is served by the bridge too, through native/fli.c.
        self._check_bridge_files_added(self._simulator("modelsim"))

    def test_vhpi_adds_the_bridge_files(self):
        # Riviera-PRO is served by the bridge too, through native/vhpi.c.
        with mock.patch.dict(os.environ):
            self._check_bridge_files_added(self._simulator("rivierapro"))

    def test_vhpi_simulators_are_told_the_configuration_by_the_environment(self):
        # Their VUnit interfaces have no run environment hook, but start vsim with this one.
        with mock.patch.dict(os.environ):
            os.environ.pop(simulator_hooks.CONFIG_FILE_VARIABLE, None)
            self._check_bridge_files_added(self._simulator("rivierapro"))
            self.assertEqual(
                os.environ[simulator_hooks.CONFIG_FILE_VARIABLE], str(self._fake_bridge().config_file)
            )

    def test_hooks_are_registered_for_every_simulator_the_bridge_serves(self):
        context = self._check_bridge_files_added(self._simulator("nvc"))
        self.assertEqual(sorted(context.hooks), ["ghdl", "modelsim", "nvc"])
        self.assertIsNotNone(context.hooks["nvc"]["run_flags"])
        self.assertIsNotNone(context.hooks["ghdl"]["elab_flags"])
        self.assertIsNotNone(context.hooks["ghdl"]["run_env"])
        self.assertIsNotNone(context.hooks["modelsim"]["process_flags"])
        # Every simulator is told where the configuration of the project is
        for simulator in ("nvc", "ghdl", "modelsim"):
            self.assertIsNotNone(context.hooks[simulator]["run_env"], simulator)

    def test_bridge_setup_failure_is_reported(self):
        context = self._context(self._simulator("nvc"))
        with mock.patch(
            "vunit_python_bridge.bridge.setup",
            side_effect=native_library.PythonBridgeError("no compiler"),
        ):
            with self.assertRaisesRegex(native_library.PythonBridgeError, "no compiler"):
                vunit_python_bridge.setup(context)

    def test_importing_the_package_has_no_side_effects(self):
        # Re-importing must not create any files or directories or run any subprocess.
        def listing():
            return sorted(
                str(path) for path in native_library.PACKAGE_PATH.rglob("*") if "__pycache__" not in str(path)
            )

        before = listing()
        with mock.patch("subprocess.run") as run_mock:
            import importlib

            for module in (native_library, bridge_setup, simulator_hooks, vunit_python_bridge):
                importlib.reload(module)
        run_mock.assert_not_called()
        self.assertEqual(listing(), before)


class _PackageSimulator:
    """
    The interface class of a simulator provided by a VUnit package, saying how it loads a native library.
    """

    name = "pkgsim"
    compile_options = []
    sim_options = []
    foreign_language_interface = "VHPIDIRECT"

    @staticmethod
    def native_library_hooks(library_file):
        return {
            "run_flags": lambda simulator_interface: [f"--load={library_file!s}"],
            "run_env": lambda simulator_interface, env: dict(env, PKGSIM="1"),
        }


def _package_simulator(**attributes):
    """
    A _PackageSimulator with some of its attributes replaced, None removing one.
    """
    return type("Simulator", (_PackageSimulator,), attributes)


def _factory(*simulator_classes):
    """
    A stand-in for the VUnit simulator factory knowing the given simulator classes.
    """
    return types.SimpleNamespace(supported_simulators=lambda: list(simulator_classes))


def _simulators(*simulator_classes, selected=None):
    """
    The simulators the bridge serves when VUnit knows the given simulator classes, the built-in
    VUnit simulators left out.
    """
    with mock.patch.object(bridge_setup, "SIMULATOR_FACTORY", _factory(*simulator_classes)):
        return bridge_setup.bridge_simulators(selected)


class TestSimulatorPackages(unittest.TestCase):
    """
    The bridge serves the simulators VUnit knows whose interface class says how by
    foreign_language_interface and native_library_hooks(library_file), as well as the built-in ones.
    """

    library_file = Path("/cache/libvunit_python_bridge.so")
    config_file = Path("/out/python_bridge/vunit_python_bridge.cfg")

    def _register(self, simulator_class, *other_classes):
        """
        The hooks registered with simulator_class selected.
        """
        context = _FakeContext(simulator_class, Path("/out"), Path("/run.py"))
        bridge = bridge_setup.PythonBridge(self.library_file, self.config_file, [])
        simulators = _simulators(simulator_class, *other_classes, selected=simulator_class.name)
        simulator_hooks.register(context, bridge, simulators)
        return context.hooks

    @unittest.skipUnless(hasattr(SimulatorFactory, "register_simulator"), "VUnit has no simulator packages")
    def test_the_simulators_are_collected_from_vunit(self):
        # A simulator registered in a VUnit simulator factory, as a package does
        factory = SimulatorFactory()
        factory.register_simulator(_PackageSimulator)
        with mock.patch.object(bridge_setup, "SIMULATOR_FACTORY", factory):
            simulators = bridge_setup.bridge_simulators()
        self.assertEqual(list(simulators), [*bridge_setup.BUILTIN_SIMULATORS, "pkgsim"])
        self.assertEqual(simulators["pkgsim"].interface, "VHPIDIRECT")
        self.assertIs(simulators["pkgsim"].native_library_hooks, _PackageSimulator.native_library_hooks)

    def test_the_built_in_simulators_are_served_without_hooks(self):
        # Also when VUnit knows simulators that do not define the attributes
        simulators = _simulators(types.SimpleNamespace(name="xsim"))
        interfaces = {name: simulator.interface for name, simulator in simulators.items()}
        self.assertEqual(interfaces, bridge_setup.BUILTIN_SIMULATORS)
        self.assertEqual({simulator.native_library_hooks for simulator in simulators.values()}, {None})

    def test_the_interface_is_taken_from_the_simulator_class(self):
        for interface in ("VHPIDIRECT", "FLI", "VHPI"):
            simulators = _simulators(_package_simulator(foreign_language_interface=interface), selected="pkgsim")
            self.assertEqual(bridge_setup.select_simulator(simulators, "pkgsim").interface, interface)

    def test_the_simulator_class_takes_precedence_over_the_built_in_simulator(self):
        simulator = _package_simulator(name="nvc", foreign_language_interface="FLI")
        self.assertEqual(_simulators(simulator, selected="nvc")["nvc"].interface, "FLI")
        hooks = self._register(simulator)["nvc"]
        # The hooks of the simulator replace the built-in ones, so the library is loaded once
        self.assertEqual(hooks["run_flags"](mock.Mock()), [f"--load={self.library_file!s}"])
        self.assertEqual(hooks["run_env"](mock.Mock(), {})["PKGSIM"], "1")

    def test_the_hooks_of_the_simulator_are_registered_with_the_configuration(self):
        hooks = self._register(_PackageSimulator)
        self.assertEqual(sorted(hooks), ["ghdl", "modelsim", "nvc", "pkgsim"])
        self.assertEqual(hooks["pkgsim"]["run_flags"](mock.Mock()), [f"--load={self.library_file!s}"])
        self.assertIsNone(hooks["pkgsim"]["elab_flags"])
        env = {"KEPT": "1"}
        result = hooks["pkgsim"]["run_env"](mock.Mock(), env)
        self.assertEqual(
            result, {"KEPT": "1", "PKGSIM": "1", simulator_hooks.CONFIG_FILE_VARIABLE: str(self.config_file)}
        )
        self.assertEqual(env, {"KEPT": "1"})

    def test_a_simulator_without_a_run_env_hook_is_told_the_configuration(self):
        simulator = _package_simulator(native_library_hooks=staticmethod(lambda library_file: {}))
        result = self._register(simulator)["pkgsim"]["run_env"](mock.Mock(), {"KEPT": "1"})
        self.assertEqual(result, {"KEPT": "1", simulator_hooks.CONFIG_FILE_VARIABLE: str(self.config_file)})

    def test_a_simulator_without_the_attributes_is_rejected_with_what_to_define(self):
        simulators = _simulators(types.SimpleNamespace(name="xsim"), _PackageSimulator)
        with self.assertRaisesRegex(
            RuntimeError,
            "requires nvc, ghdl, modelsim, rivierapro, pkgsim, .*which xsim does not.*define "
            "foreign_language_interface.*native_library_hooks",
        ):
            bridge_setup.select_simulator(simulators, "xsim")

    def test_both_attributes_are_needed(self):
        for missing in ("foreign_language_interface", "native_library_hooks"):
            with self.assertRaisesRegex(RuntimeError, f"pkgsim simulator interface defines .* but not {missing}"):
                _simulators(_package_simulator(**{missing: None}), selected="pkgsim")

    def test_a_simulator_that_is_not_selected_is_not_checked(self):
        broken = (
            _package_simulator(name="half", native_library_hooks=None),
            _package_simulator(name="unknown", foreign_language_interface="VHPI_DIRECT"),
            _package_simulator(name="uncallable", native_library_hooks="--load"),
        )
        simulators = _simulators(*broken, selected="nvc")
        self.assertNotIn("half", simulators)
        # Only the hooks of the selected simulator are called
        called = []
        counting = _package_simulator(
            name="counting", native_library_hooks=staticmethod(lambda library_file: called.append(1) or {})
        )
        hooks = self._register(_PackageSimulator, counting, *broken)
        self.assertEqual(sorted(hooks), ["ghdl", "modelsim", "nvc", "pkgsim"])
        self.assertEqual(called, [])

    def test_an_unknown_interface_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "foreign_language_interface of the pkgsim .* is 'VHPI_DIRECT'"):
            _simulators(_package_simulator(foreign_language_interface="VHPI_DIRECT"), selected="pkgsim")

    def test_hooks_that_cannot_be_called_are_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "native_library_hooks of the pkgsim .* is not callable"):
            _simulators(_package_simulator(native_library_hooks="--load"), selected="pkgsim")

    def test_hooks_that_are_not_a_dict_are_rejected(self):
        simulator = _package_simulator(native_library_hooks=staticmethod(lambda library_file: ["--load"]))
        with self.assertRaisesRegex(RuntimeError, "returned list, it must return a dict"):
            self._register(simulator)

    def test_unknown_hook_kinds_are_rejected(self):
        simulator = _package_simulator(native_library_hooks=staticmethod(lambda library_file: {"sim_flags": list}))
        with self.assertRaisesRegex(RuntimeError, "unknown keys sim_flags, the keys are elab_flags, run_flags"):
            self._register(simulator)

    def test_vhpidirect_names_the_library_file(self):
        with create_tempdir() as tempdir:
            run_script = _write_run_script(tempdir / "run.py")
            with mock.patch("vunit_python_bridge.bridge.prepare_library", return_value=self.library_file) as prepare:
                # A backend that GHDL links ahead of time does not matter to another simulator
                bridge = bridge_setup.setup(tempdir / "out", run_script, "pkgsim", "/sim/bin", "llvm", "VHPIDIRECT")
            text = bridge.vhdl_files[0].read_text(encoding="utf-8")
        self.assertIsNone(prepare.call_args.args[1])
        self.assertIn('"VHPIDIRECT libvunit_python_bridge.so vpy_begin"', text)

    def test_the_package_setup_serves_the_simulator(self):
        with create_tempdir() as tempdir:
            run_script = _write_run_script(tempdir / "run.py")
            context = _FakeContext(_PackageSimulator, tempdir / "out", run_script, "/sim/bin")
            fake_bridge = bridge_setup.PythonBridge(self.library_file, self.config_file, [])
            with (
                mock.patch("vunit_python_bridge.bridge.setup", return_value=fake_bridge) as setup_mock,
                mock.patch.object(bridge_setup, "SIMULATOR_FACTORY", _factory(_PackageSimulator)),
            ):
                vunit_python_bridge.setup(context)
        self.assertEqual(setup_mock.call_args.args[2:], ("pkgsim", "/sim/bin", None, "VHPIDIRECT"))
        self.assertEqual(context.hooks["pkgsim"]["run_flags"](mock.Mock()), [f"--load={self.library_file!s}"])


class TestRelativeFileBase(unittest.TestCase):
    """
    set_relative_file_base() and the python_file_base_pkg generated by setup(), giving
    base_path of python_pkg its directory.
    """

    def setUp(self):
        self.tempdir_cm = create_tempdir()
        self.tempdir = self.tempdir_cm.__enter__()
        self.addCleanup(self.tempdir_cm.__exit__, None, None, None)
        self.run_script = _write_run_script(self.tempdir / "run.py")
        self._reset()
        self.addCleanup(self._reset)
        # The environment variable of the shell running the tests must not leak in
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop(vunit_python_bridge.FILE_BASE_VARIABLE, None)

    @staticmethod
    def _reset():
        file_base._relative_file_base = None  # pylint: disable=protected-access
        file_base._setup_done = False  # pylint: disable=protected-access

    def _setup(self, name="nvc"):
        """
        Set the package up for a simulator, with bridge.setup() stubbed,
        and return the context and the generated package.
        """
        context = _FakeContext(types.SimpleNamespace(name=name), self.tempdir / "out", self.run_script, "/sim/bin")
        fake_bridge = bridge_setup.PythonBridge(
            library_file=Path("/fake/libvunit_python_bridge.so"),
            config_file=Path("/fake/vunit_python_bridge.cfg"),
            vhdl_files=[],
        )
        with (
            mock.patch("vunit_python_bridge.bridge.setup", return_value=fake_bridge),
            mock.patch("vunit_python_bridge.simulator_hooks.register"),
        ):
            vunit_python_bridge.setup(context)
        package = self.tempdir / "out" / "python_bridge" / "vhdl" / "python_file_base_pkg.vhd"
        return context, package

    def _constant(self, package):
        """
        The value expression of p_relative_file_base in the generated package.
        """
        text = package.read_text(encoding="ascii")
        match = re.search(r"constant p_relative_file_base : string := (.*);\n", text)
        self.assertIsNotNone(match, text)
        return match.group(1)

    def test_unset_gives_an_empty_constant(self):
        _, package = self._setup()
        self.assertIn("package python_file_base_pkg is", package.read_text(encoding="ascii"))
        self.assertEqual(self._constant(package), '""')

    def test_set_gives_the_absolute_directory(self):
        vunit_python_bridge.set_relative_file_base(self.tempdir)
        _, package = self._setup()
        self.assertEqual(self._constant(package), f'"{self.tempdir.as_posix()}"')

    def test_relative_directory_is_taken_from_the_working_directory(self):
        (self.tempdir / "base").mkdir()
        cwd = os.getcwd()
        os.chdir(self.tempdir)
        self.addCleanup(os.chdir, cwd)
        vunit_python_bridge.set_relative_file_base("base")
        # Changing the working directory later does not change the base directory
        os.chdir(cwd)
        _, package = self._setup()
        self.assertEqual(self._constant(package), f'"{(self.tempdir / "base").as_posix()}"')

    def test_not_a_directory_is_rejected(self):
        file_name = self.tempdir / "file.txt"
        file_name.write_text("", encoding="utf-8")
        for directory in (file_name, self.tempdir / "missing"):
            with self.assertRaisesRegex(ValueError, "is not an existing directory"):
                vunit_python_bridge.set_relative_file_base(directory)

    def test_setting_after_setup_is_rejected(self):
        self._setup()
        with self.assertRaisesRegex(RuntimeError, "must be called before"):
            vunit_python_bridge.set_relative_file_base(self.tempdir)

    def test_quotes_are_doubled(self):
        directory = self.tempdir / 'a"b'
        directory.mkdir()
        vunit_python_bridge.set_relative_file_base(directory)
        _, package = self._setup()
        self.assertEqual(self._constant(package), f'"{self.tempdir.as_posix()}/a""b"')

    def test_non_ascii_is_given_as_utf8_bytes(self):
        directory = self.tempdir / "å b"
        directory.mkdir()
        vunit_python_bridge.set_relative_file_base(directory)
        _, package = self._setup()
        # The package itself is ASCII
        package.read_bytes().decode("ascii")
        self.assertEqual(
            self._constant(package), f'"{self.tempdir.as_posix()}/" & character\'val(195) & character\'val(165) & " b"'
        )

    def test_literal_encoding(self):
        # pylint: disable=protected-access
        encode = file_base._vhdl_string_literal
        self.assertEqual(encode(""), '""')
        self.assertEqual(encode('"'), '""""')
        # A string expression, not a lone character
        self.assertEqual(encode("é"), "\"\" & character'val(195) & character'val(169)")
        self.assertEqual(encode("a\tb"), '"a" & character\'val(9) & "b"')

    def _set_variable(self, value):
        os.environ[vunit_python_bridge.FILE_BASE_VARIABLE] = str(value)

    def _literal(self, directory):
        return f'"{directory.as_posix()}"'

    def test_variable_only(self):
        self._set_variable(self.tempdir)
        _, package = self._setup()
        self.assertEqual(self._constant(package), self._literal(self.tempdir))

    def test_variable_and_function_with_the_same_directory(self):
        vunit_python_bridge.set_relative_file_base(self.tempdir)
        # The same directory by another name, compared resolved
        self._set_variable(self.tempdir / "." / "sub" / "..")
        (self.tempdir / "sub").mkdir()
        with self.assertNoLogs(file_base.LOGGER):
            _, package = self._setup()
        self.assertEqual(self._constant(package), self._literal(self.tempdir))

    def test_variable_takes_precedence_over_the_function(self):
        (self.tempdir / "function").mkdir()
        (self.tempdir / "variable").mkdir()
        vunit_python_bridge.set_relative_file_base(self.tempdir / "function")
        self._set_variable(self.tempdir / "variable")
        with self.assertLogs(file_base.LOGGER, "WARNING") as logs:
            _, package = self._setup()
        self.assertEqual(self._constant(package), self._literal(self.tempdir / "variable"))
        self.assertEqual(len(logs.output), 1)
        self.assertIn(vunit_python_bridge.FILE_BASE_VARIABLE, logs.output[0])
        self.assertIn(str(self.tempdir / "variable"), logs.output[0])
        self.assertIn(str(self.tempdir / "function"), logs.output[0])
        self.assertIn("takes precedence", logs.output[0])

    def test_empty_variable_is_unset(self):
        self._set_variable("")
        _, package = self._setup()
        self.assertEqual(self._constant(package), '""')

        self._reset()
        vunit_python_bridge.set_relative_file_base(self.tempdir)
        with self.assertNoLogs(file_base.LOGGER):
            _, package = self._setup()
        self.assertEqual(self._constant(package), self._literal(self.tempdir))

    def test_relative_variable_is_taken_from_the_working_directory_at_setup(self):
        (self.tempdir / "base").mkdir()
        self._set_variable("base")
        cwd = os.getcwd()
        os.chdir(self.tempdir)
        self.addCleanup(os.chdir, cwd)
        _, package = self._setup()
        self.assertEqual(self._constant(package), self._literal(self.tempdir / "base"))

    def test_variable_not_a_directory_is_rejected_at_setup(self):
        missing = self.tempdir / "missing"
        self._set_variable(missing)
        with self.assertRaises(ValueError) as ctx:
            self._setup()
        self.assertIn(vunit_python_bridge.FILE_BASE_VARIABLE, str(ctx.exception))
        self.assertIn(str(missing), str(ctx.exception))
        self.assertIn("is not an existing directory", str(ctx.exception))

    def test_variable_is_not_read_at_import(self):
        self._set_variable(self.tempdir / "missing")
        import importlib

        importlib.reload(vunit_python_bridge)
        self.assertIsNone(file_base._relative_file_base)  # pylint: disable=protected-access

    def test_bridge_and_vhpi_add_the_package(self):
        for name in ("nvc", "ghdl", "modelsim", "rivierapro"):
            self._reset()
            context, package = self._setup(name)
            self.assertIn(("python_bridge", package), context.added_files, name)
            self.assertTrue(package.is_file(), name)


class TestBridgePackageSubstitution(unittest.TestCase):
    """
    Library token substitution into the generated python_bridge_pkg.vhd.
    """

    def setUp(self):
        self.tempdir_cm = create_tempdir()
        self.tempdir = self.tempdir_cm.__enter__()
        self.addCleanup(self.tempdir_cm.__exit__, None, None, None)
        self.run_script = _write_run_script(self.tempdir / "run.py")

    def _setup(self, simulator_name, backend=None, library_file_name="libvunit_python_bridge.so"):
        fake_library_file = self.tempdir / "cache" / library_file_name
        with mock.patch("vunit_python_bridge.bridge.prepare_library", return_value=fake_library_file):
            return bridge_setup.setup(self.tempdir / "out", self.run_script, simulator_name, "/sim/bin", backend)

    def _fli_setup(self):
        return self._setup("modelsim", library_file_name="libvunit_python_bridge_fli.so")

    def _ffi_text(self, bridge):
        for path in bridge.vhdl_files:
            if path.name == "python_bridge_pkg.vhd":
                return path.read_text(encoding="utf-8")
        self.fail("python_bridge_pkg.vhd not found among bridge.vhdl_files")
        return ""

    def test_generated_package_is_the_private_bridge_package(self):
        text = self._ffi_text(self._setup("nvc"))
        self.assertIn("package python_bridge_pkg is", text)
        self.assertIn("package body python_bridge_pkg is", text)

    def test_exports_match_the_native_library(self):
        text = self._ffi_text(self._setup("nvc"))
        declared = set(re.findall(r'VHPIDIRECT \S+ (\w+)"', text))
        self.assertEqual(declared, set(EXPECTED_EXPORTS))

    def test_token_is_the_file_name_or_the_link_flag_of_the_backend(self):
        # Only the GHDL backends linking ahead of time get the linker flag
        for simulator_name, backend, token in (
            ("nvc", None, "libvunit_python_bridge.so"),
            ("ghdl", "mcode", "libvunit_python_bridge.so"),
            ("ghdl", "llvm-jit", "libvunit_python_bridge.so"),
            ("ghdl", "llvm", "-lvunit_python_bridge"),
            ("ghdl", "gcc", "-lvunit_python_bridge"),
        ):
            with self.subTest(simulator=simulator_name, backend=backend):
                self.assertIn(f'"VHPIDIRECT {token} vpy_begin"', self._ffi_text(self._setup(simulator_name, backend)))

    def test_no_remaining_placeholder(self):
        for bridge in (self._setup("nvc"), self._fli_setup()):
            text = self._ffi_text(bridge)
            self.assertNotIn("{library}", text)
            self.assertNotIn("{foreign:vpy_", text)

    def test_fli_attributes_name_the_wrapper_and_the_library_path(self):
        # Questa resolves the absolute path, so the library stays in the cache.
        bridge = self._fli_setup()
        text = self._ffi_text(bridge)
        self.assertIn(f'"fli_vpy_begin {bridge.library_file!s}"', text)
        self.assertIn(f'"fli_vpy_result_read_reals {bridge.library_file!s}"', text)
        attributes = [line for line in text.splitlines() if "attribute foreign" in line]
        self.assertEqual([line for line in attributes if "VHPIDIRECT" in line or "{foreign:" in line], [])

    def test_fli_attributes_cover_every_entry_point(self):
        bridge = self._fli_setup()
        text = self._ffi_text(bridge)
        declared = set(re.findall(r'"fli_(\w+) \S+"', text))
        self.assertEqual(declared, set(EXPECTED_EXPORTS))

    def test_fli_library_is_the_fli_variant(self):
        with mock.patch("vunit_python_bridge.bridge.prepare_library") as prepare_mock:
            prepare_mock.return_value = self.tempdir / "cache" / "libvunit_python_bridge_fli.so"
            bridge_setup.setup(self.tempdir / "out", self.run_script, "modelsim", "/sim/bin")
        # The simulator prefix selects the FLI variant of the library.
        self.assertEqual(prepare_mock.call_args.args[1], Path("/sim/bin"))

    def test_fli_without_a_simulator_prefix_raises(self):
        # The FLI variant is built against the simulator installation, so there has to be one.
        with self.assertRaisesRegex(RuntimeError, "it was not found"):
            bridge_setup.setup(self.tempdir / "out", self.run_script, "modelsim", None)

    def test_no_simulator_prefix_for_vhpidirect(self):
        with mock.patch("vunit_python_bridge.bridge.prepare_library") as prepare_mock:
            prepare_mock.return_value = self.tempdir / "cache" / "libvunit_python_bridge.so"
            bridge_setup.setup(self.tempdir / "out", self.run_script, "nvc", "/sim/bin")
        self.assertIsNone(prepare_mock.call_args.args[1])

    def test_unsupported_simulator_raises(self):
        with self.assertRaisesRegex(RuntimeError, "which xsim does not"):
            self._setup("xsim")

    def test_vhpi_attributes_name_the_library_without_its_suffix_and_the_entry_point(self):
        # Riviera-PRO adds the suffix, and matches the library to the name native/vhpi.c registers.
        bridge = self._setup("rivierapro", library_file_name="libvunit_python_bridge_vhpi.so")
        text = self._ffi_text(bridge)
        library = bridge.library_file.with_suffix("")
        self.assertIn(f'"VHPI {library!s} vpy_begin"', text)
        self.assertEqual(set(re.findall(r'"VHPI \S+ (\w+)"', text)), set(EXPECTED_EXPORTS))
        source = (native_library.NATIVE_PATH / "vhpi.c").read_text(encoding="utf-8")
        self.assertIn(f'#define LIBRARY_NAME "{library.name}"', source)

    def test_vhpi_front_end_registers_every_entry_point(self):
        source = (native_library.NATIVE_PATH / "vhpi.c").read_text(encoding="utf-8")
        registered = re.findall(r'register_entry_point\(vhpi\w+, "(\w+)", vhpi_(\w+)\);', source)
        self.assertEqual({name for name, _ in registered}, set(EXPECTED_EXPORTS))
        self.assertEqual([name for name, wrapper in registered if name != wrapper], [])

    def test_vhpi_library_path_with_a_space_raises(self):
        with self.assertRaisesRegex(RuntimeError, "has a space.*VUNIT_PYTHON_BRIDGE_LIBRARY_DIR"):
            self._setup("rivierapro", library_file_name="my dir/libvunit_python_bridge_vhpi.so")

    def test_vhpi_library_is_the_vhpi_variant(self):
        with mock.patch("vunit_python_bridge.bridge.prepare_library") as prepare_mock:
            prepare_mock.return_value = self.tempdir / "cache" / "libvunit_python_bridge_vhpi.so"
            bridge_setup.setup(self.tempdir / "out", self.run_script, "rivierapro", "/sim/bin")
        self.assertEqual(prepare_mock.call_args.args[1:], (Path("/sim/bin"), "vhpi"))

    def test_all_vhpidirect_tokens_fit_ghdl_limit(self):
        for simulator_name, backend in (
            ("nvc", None),
            ("ghdl", "mcode"),
            ("ghdl", "llvm"),
            ("ghdl", "gcc"),
        ):
            bridge = self._setup(simulator_name, backend)
            text = self._ffi_text(bridge)
            tokens = re.findall(r'VHPIDIRECT\s+(\S+)\s+\S+"', text)
            self.assertTrue(tokens, "no VHPIDIRECT tokens found")
            for token in tokens:
                self.assertLessEqual(len(token), 32, f"token {token!r} exceeds GHDL's 32 character limit")
                self.assertNotIn(" ", token)


@unittest.skipIf(sys.platform == "win32", "POSIX build/cache behavior")
class TestPosixBuildAndCache(unittest.TestCase):
    """
    Compilation and caching of the native bridge library on Linux/macOS.

    Only a couple of real compiles happen here (gcc + Python headers are
    available in this environment); everything else is asserted not to compile.
    """

    def setUp(self):
        self.tempdir_cm = create_tempdir()
        self.tempdir = self.tempdir_cm.__enter__()
        self.addCleanup(self.tempdir_cm.__exit__, None, None, None)
        self.run_script = _write_run_script(self.tempdir / "run.py")
        environment = mock.patch.dict(os.environ, {native_library.LIBRARY_DIR_VARIABLE: str(self.tempdir / "cache")})
        environment.start()
        self.addCleanup(environment.stop)

    def _setup(self, output_path=None):
        return bridge_setup.setup(output_path or self.tempdir / "out", self.run_script)

    def test_first_setup_compiles_and_names_library(self):
        bridge = self._setup()
        self.assertTrue(bridge.library_file.is_file())
        self.assertEqual(bridge.library_file.name, "libvunit_python_bridge.so")

    def test_second_setup_reuses_cache_without_compiling(self):
        self._setup()
        with mock.patch("subprocess.run") as run_mock:
            bridge = self._setup()
        run_mock.assert_not_called()
        self.assertTrue(bridge.library_file.is_file())

    def test_changed_source_gets_new_cache_dir_and_recompiles(self):
        first = self._setup()

        modified_native = self.tempdir / "native"
        shutil.copytree(native_library.NATIVE_PATH, modified_native)
        with (modified_native / "error.c").open("a", encoding="utf-8") as fptr:
            fptr.write("\n/* test tweak */\n")

        with mock.patch("vunit_python_bridge.native_library.NATIVE_PATH", modified_native):
            second = self._setup()

        self.assertNotEqual(first.library_file.parent, second.library_file.parent)
        self.assertTrue(second.library_file.is_file())

    def test_compile_failure_raises_with_compiler_output(self):
        fake_proc = mock.Mock(returncode=1, stdout=b"bogus.c:1:1: error: fake failure\n")
        with mock.patch("subprocess.run", return_value=fake_proc):
            with self.assertRaisesRegex(RuntimeError, "fake failure"):
                self._setup()

    def test_missing_python_h_raises_actionable_error(self):
        empty_include_dir = self.tempdir / "no_headers"
        empty_include_dir.mkdir()
        real_get_paths = native_library.sysconfig.get_paths

        def fake_get_paths():
            paths = dict(real_get_paths())
            paths["include"] = str(empty_include_dir)
            paths["platinclude"] = str(empty_include_dir)
            return paths

        with mock.patch("vunit_python_bridge.native_library.sysconfig.get_paths", side_effect=fake_get_paths):
            with self.assertRaisesRegex(RuntimeError, "Python.h"):
                self._setup()

    def _static_python(self, libdir):
        """
        sysconfig of a statically linked Python with libdir as LIBDIR
        """
        real_get_config_var = native_library.sysconfig.get_config_var

        def fake_get_config_var(name):
            # A static build is not a macOS framework build either
            if name == "Py_ENABLE_SHARED":
                return 0
            if name == "PYTHONFRAMEWORK":
                return ""
            if name == "LIBDIR":
                return str(libdir)
            return real_get_config_var(name)

        return mock.patch.object(native_library.sysconfig, "get_config_var", side_effect=fake_get_config_var)

    def test_static_only_python_raises(self):
        libdir = self.tempdir / "static lib"
        libdir.mkdir()
        with self._static_python(libdir):
            with self.assertRaisesRegex(RuntimeError, f"shared Python library.*no {re.escape(str(libdir))}"):
                native_library._python_library()

    def test_static_python_with_a_shared_library_uses_it(self):
        # conda-forge: the python executable is static, LIBDIR has libpython3.X.so too
        libdir = self.tempdir / "conda lib"
        libdir.mkdir()
        version = f"{sys.version_info[0]}.{sys.version_info[1]}{getattr(sys, 'abiflags', '')}"
        library = libdir / f"libpython{version}{'.dylib' if sys.platform == 'darwin' else '.so'}"
        library.write_bytes(b"")
        with self._static_python(libdir):
            self.assertEqual(native_library._python_library(), library.resolve())

    def test_free_threaded_python_raises(self):
        real_get_config_var = native_library.sysconfig.get_config_var

        def fake_get_config_var(name):
            if name == "Py_GIL_DISABLED":
                return 1
            return real_get_config_var(name)

        with mock.patch("vunit_python_bridge.native_library.sysconfig.get_config_var", side_effect=fake_get_config_var):
            with self.assertRaisesRegex(RuntimeError, "free-threaded"):
                self._setup()

    def _unwritable_directory(self):
        """
        A directory that cannot be created, also when running as root: its parent is a file.
        """
        blocker = self.tempdir / "blocker"
        blocker.write_text("", encoding="utf-8")
        return blocker / "cache"

    def test_unwritable_default_directory_fails_pointing_to_the_variable(self):
        os.environ.pop(native_library.LIBRARY_DIR_VARIABLE)
        with mock.patch("vunit_python_bridge.bridge.library_directory", return_value=self._unwritable_directory()):
            with self.assertRaisesRegex(
                native_library.PythonBridgeError, r"blocker.*\(the default\).*Set VUNIT_PYTHON_BRIDGE_LIBRARY_DIR"
            ):
                self._setup()

    def test_unwritable_directory_set_by_the_user_fails(self):
        os.environ[native_library.LIBRARY_DIR_VARIABLE] = str(self._unwritable_directory())
        with mock.patch("subprocess.run") as run_mock:
            with self.assertRaisesRegex(
                native_library.PythonBridgeError, r"blocker.*\(set by VUNIT_PYTHON_BRIDGE_LIBRARY_DIR\)"
            ):
                self._setup()
        run_mock.assert_not_called()

    @unittest.skipUnless(hasattr(os, "ST_NOEXEC"), "no noexec mount flag on this platform")
    def test_noexec_output_path_raises_before_compiling(self):
        real_statvfs = os.statvfs

        def fake_statvfs(path):
            result = real_statvfs(path)
            return mock.Mock(f_flag=result.f_flag | os.ST_NOEXEC)

        with mock.patch("os.statvfs", side_effect=fake_statvfs), mock.patch("subprocess.run") as run_mock:
            with self.assertRaisesRegex(native_library.PythonBridgeError, "noexec.*VUNIT_PYTHON_BRIDGE_LIBRARY_DIR"):
                self._setup()
        run_mock.assert_not_called()

    def test_library_that_does_not_load_raises_with_the_loader_error(self):
        # The simulators hide why they could not load it. A fresh library directory holds the
        # broken library, since a library loaded before is not loaded again.
        built = self._setup().library_file
        broken_dir = self.tempdir / "broken"
        broken = broken_dir / built.relative_to(self.tempdir / "cache")
        broken.parent.mkdir(parents=True)
        broken.write_bytes(b"not a shared library")
        with mock.patch.dict(os.environ, {native_library.LIBRARY_DIR_VARIABLE: str(broken_dir)}):
            with self.assertRaisesRegex(
                native_library.PythonBridgeError, f"{re.escape(str(broken))} does not load: .+"
            ):
                self._setup()

    def test_library_exports_exactly_the_contract(self):
        nm = shutil.which("nm")
        if nm is None:
            self.skipTest("nm is not available")
        bridge = self._setup()
        # macOS lists the external symbols of a dylib with -gU and prefixes C names with "_"
        darwin = sys.platform == "darwin"
        options = ["-gU"] if darwin else ["-D", "--defined-only"]
        proc = subprocess.run(
            [nm, *options, str(bridge.library_file)],
            check=True,
            capture_output=True,
            text=True,
        )
        exported = set()
        for line in proc.stdout.splitlines():
            fields = line.split()
            if len(fields) >= 3 and fields[-2] in "TtWwDdBb":
                exported.add(fields[-1][1:] if darwin and fields[-1].startswith("_") else fields[-1])
        # -fvisibility=hidden plus VPY_EXPORT: only the contract is exported,
        # no bridge internals (vpy_initialize, vpy_set_error, ...) leak out.
        # Older binutils (EL8) also list the symbols the linker defines in every library.
        exported -= {"_edata", "_end", "__bss_start"}
        self.assertEqual(exported, set(EXPECTED_EXPORTS))

    def _fake_simulator_prefix(self):
        """
        A simulator installation with just the FLI header the build needs.
        """
        include = self.tempdir / "questa" / "include"
        include.mkdir(parents=True)
        (include / "mti.h").write_text("/* fake */\n", encoding="utf-8")
        prefix = self.tempdir / "questa" / "bin"
        prefix.mkdir()
        return prefix

    @staticmethod
    def _compiler_stub(calls):
        """
        Stand in for the C compiler: record the command and create its output.
        """

        def run(cmd, **kwargs):  # pylint: disable=unused-argument
            calls.append(cmd)
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"")
            return mock.Mock(returncode=0, stdout=b"")

        return run

    def test_fli_variant_adds_the_front_end_and_the_simulator_headers(self):
        prefix = self._fake_simulator_prefix()
        calls = []
        with mock.patch("subprocess.run", side_effect=self._compiler_stub(calls)):
            library_file = native_library.prepare_library(self.tempdir / "out", prefix, "fli")
        self.assertEqual(len(calls), 1)
        self.assertEqual(library_file.name, "libvunit_python_bridge_fli.so")
        self.assertIn(str(native_library.NATIVE_PATH / "fli.c"), calls[0])
        self.assertIn(f"-I{prefix.parent / 'include'!s}", calls[0])

    def test_vhpi_variant_adds_the_front_end_and_the_simulator_headers(self):
        prefix = self.tempdir / "riviera" / "bin"
        prefix.mkdir(parents=True)
        include = prefix.parent / "interfaces" / "include"
        include.mkdir(parents=True)
        (include / "vhpi_user.h").write_text("/* fake */\n", encoding="utf-8")
        calls = []
        with mock.patch("subprocess.run", side_effect=self._compiler_stub(calls)):
            library_file = native_library.prepare_library(self.tempdir / "out", prefix, "vhpi")
        self.assertEqual(library_file.name, "libvunit_python_bridge_vhpi.so")
        self.assertIn(str(native_library.NATIVE_PATH / "vhpi.c"), calls[0])
        self.assertNotIn(str(native_library.NATIVE_PATH / "fli.c"), calls[0])
        self.assertIn(f"-I{include.resolve()!s}", calls[0])

    def test_missing_vhpi_user_h_raises_actionable_error(self):
        prefix = self.tempdir / "riviera" / "bin"
        prefix.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "vhpi_user.h"):
            native_library.prepare_library(self.tempdir / "out", prefix, "vhpi")

    def test_vhpidirect_variant_omits_the_front_end(self):
        calls = []
        # The stub compiler writes no real library
        with mock.patch("subprocess.run", side_effect=self._compiler_stub(calls)), mock.patch("ctypes.CDLL"):
            library_file = native_library.prepare_library(self.tempdir / "out", None, None)
        self.assertEqual(library_file.name, "libvunit_python_bridge.so")
        self.assertNotIn(str(native_library.NATIVE_PATH / "fli.c"), calls[0])
        self.assertNotIn(str(native_library.NATIVE_PATH / "vhpi.c"), calls[0])

    def test_fli_and_vhpidirect_variants_are_cached_separately(self):
        prefix = self._fake_simulator_prefix()
        calls = []
        # The stub compiler writes no real library
        with mock.patch("subprocess.run", side_effect=self._compiler_stub(calls)), mock.patch("ctypes.CDLL"):
            vhpidirect = native_library.prepare_library(self.tempdir / "out", None, None)
            fli = native_library.prepare_library(self.tempdir / "out", prefix, "fli")
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(fli.parent, vhpidirect.parent)

    def test_second_fli_setup_reuses_cache_without_compiling(self):
        prefix = self._fake_simulator_prefix()
        with mock.patch("subprocess.run", side_effect=self._compiler_stub([])):
            first = native_library.prepare_library(self.tempdir / "out", prefix, "fli")
        with mock.patch("subprocess.run") as run_mock:
            second = native_library.prepare_library(self.tempdir / "out", prefix, "fli")
        run_mock.assert_not_called()
        self.assertEqual(first, second)

    def test_another_simulator_installation_gets_its_own_cache_dir(self):
        first_prefix = self._fake_simulator_prefix()
        other = self.tempdir / "other_questa"
        (other / "include").mkdir(parents=True)
        (other / "include" / "mti.h").write_text("/* fake */\n", encoding="utf-8")
        (other / "bin").mkdir()
        calls = []
        with mock.patch("subprocess.run", side_effect=self._compiler_stub(calls)):
            first = native_library.prepare_library(self.tempdir / "out", first_prefix, "fli")
            second = native_library.prepare_library(self.tempdir / "out", other / "bin", "fli")
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(first.parent, second.parent)

    def test_missing_mti_h_raises_actionable_error(self):
        prefix = self.tempdir / "questa" / "bin"
        prefix.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "mti.h"):
            native_library.prepare_library(self.tempdir / "out", prefix, "fli")

    def test_no_prebuilt_library_in_repository(self):
        # Linux libraries are built on first use and Windows DLLs are added to releases by CI
        matches = []
        for pattern in ["*.so", "*.dll"]:
            matches += glob(str(native_library.PACKAGE_PATH / "**" / pattern), recursive=True)
        self.assertEqual(matches, [])


def _config_keys(text):
    return dict(line.split("=", 1) for line in text.splitlines())


class TestPythonPath(unittest.TestCase):
    """
    _make_pythonpath_absolute: vsim runs in the test output directory, not in the current one
    """

    def test_relative_entries_resolved_against_current_directory(self):
        value = os.pathsep.join(["models", "", os.path.abspath("/abs")])
        with mock.patch.dict(os.environ, {"PYTHONPATH": value}):
            bridge_setup._make_pythonpath_absolute()  # pylint: disable=protected-access
            entries = os.environ["PYTHONPATH"].split(os.pathsep)
        self.assertEqual(entries, [os.path.abspath("models"), os.getcwd(), os.path.abspath("/abs")])

    def test_unset_stays_unset(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("PYTHONPATH", None)
            bridge_setup._make_pythonpath_absolute()  # pylint: disable=protected-access
            self.assertNotIn("PYTHONPATH", os.environ)


class TestConfigFile(unittest.TestCase):
    """
    _config_text / _write_if_changed
    """

    def test_config_keys_linux(self):
        with mock.patch("sys.platform", "linux"):
            text = bridge_setup._config_text("/run/script/dir")  # pylint: disable=protected-access
        keys = _config_keys(text)
        self.assertEqual(set(keys), {"executable", "prefix", "runtime", "run_script_dir"})
        self.assertEqual(keys["executable"], sys.executable)
        self.assertEqual(keys["prefix"], sys.prefix)
        self.assertEqual(keys["runtime"], str(bridge_setup.RUNTIME_SOURCE))
        self.assertEqual(keys["run_script_dir"], "/run/script/dir")

    def test_config_keys_windows_include_python_dll(self):
        with (
            mock.patch("sys.platform", "win32"),
            mock.patch("vunit_python_bridge.bridge.windows_python_dll", return_value=r"C:\python.dll"),
        ):
            text = bridge_setup._config_text("/run/script/dir")  # pylint: disable=protected-access
        keys = _config_keys(text)
        self.assertEqual(keys["python_dll"], r"C:\python.dll")

    def test_write_if_changed_does_not_rewrite_identical_content(self):
        with create_tempdir() as tempdir:
            path = tempdir / "file.txt"
            bridge_setup._write_if_changed(path, "hello")  # pylint: disable=protected-access
            mtime_before = path.stat().st_mtime_ns
            bridge_setup._write_if_changed(path, "hello")  # pylint: disable=protected-access
            self.assertEqual(path.stat().st_mtime_ns, mtime_before)

    def test_write_if_changed_rewrites_changed_content(self):
        with create_tempdir() as tempdir:
            path = tempdir / "file.txt"
            bridge_setup._write_if_changed(path, "hello")  # pylint: disable=protected-access
            bridge_setup._write_if_changed(path, "world")  # pylint: disable=protected-access
            self.assertEqual(path.read_text(encoding="utf-8"), "world")

    def test_run_script_dir_is_the_directory_of_the_run_script(self):
        with create_tempdir() as tempdir:
            run_script = _write_run_script(tempdir / "run.py")
            fake_library_file = tempdir / "cache" / "libvunit_python_bridge.so"
            with mock.patch("vunit_python_bridge.bridge.prepare_library", return_value=fake_library_file):
                bridge = bridge_setup.setup(tempdir / "out", run_script)
            self.assertEqual(bridge.config_file, tempdir / "out" / "python_bridge" / bridge_setup.CONFIG_FILE_NAME)
            config = bridge.config_file.read_text(encoding="utf-8")
            keys = _config_keys(config)
            self.assertEqual(keys["run_script_dir"], str(tempdir.resolve()))

    def test_config_paths_with_spaces_and_unicode_written_as_utf8(self):
        with create_tempdir() as tempdir:
            weird_dir = tempdir / "weird dir \u00e5\u00e4\u00f6 \u65e5\u672c\u8a9e"
            weird_dir.mkdir()
            with mock.patch("sys.platform", "linux"):
                text = bridge_setup._config_text(str(weird_dir))  # pylint: disable=protected-access
            self.assertIn(str(weird_dir), text)
            path = tempdir / "cfg"
            bridge_setup._write_if_changed(path, text)  # pylint: disable=protected-access
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_line_break_in_path_raises(self):
        with mock.patch("sys.executable", "/usr/bin/py\nthon"):
            with self.assertRaisesRegex(RuntimeError, "line breaks"):
                bridge_setup._config_text("/run/script/dir")  # pylint: disable=protected-access


class TestLibraryDirectory(unittest.TestCase):
    """
    Where the bridge libraries are built or copied.
    """

    def _directory(self, platform, environment):
        with (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch("sys.platform", platform),
            mock.patch("pathlib.Path.home", return_value=Path("/home/user")),
        ):
            return native_library.library_directory()

    def test_variable_overrides_the_default(self):
        self.assertEqual(
            self._directory("linux", {native_library.LIBRARY_DIR_VARIABLE: "/exec/ok"}), Path("/exec/ok").absolute()
        )

    def test_default_is_a_directory_in_the_home_directory(self):
        for platform in ("linux", "darwin", "win32"):
            self.assertEqual(self._directory(platform, {}), Path("/home/user/.vunit-python-bridge"), platform)


class TestWindowsLoadCheck(unittest.TestCase):
    """
    The Windows check that the library loads from its directory, with ctypes mocked. On Linux and
    macOS, TestPosixBuildAndCache tests the noexec check (test_noexec_output_path_raises_before_compiling)
    and the load check (test_library_that_does_not_load_raises_with_the_loader_error).
    """

    @staticmethod
    def _failing_load(winerror):
        exc = OSError(f"[WinError {winerror}] blocked")
        exc.winerror = winerror  # only set by Windows itself
        return mock.patch("ctypes.CDLL", side_effect=exc)

    def test_library_blocked_by_an_execution_policy_points_to_the_variable(self):
        for winerror in (1260, 577, 4551):
            with self._failing_load(winerror):
                with self.assertRaisesRegex(
                    native_library.PythonBridgeError,
                    f"execution policy.*WinError {winerror}.*VUNIT_PYTHON_BRIDGE_LIBRARY_DIR",
                ):
                    native_library.check_windows_load(Path("C:/lib/dir/vunit_python_bridge.dll"))

    def test_other_load_failure_is_reported_with_the_reason(self):
        with self._failing_load(126):
            with self.assertRaisesRegex(native_library.PythonBridgeError, "vunit_python_bridge.dll does not load.*126"):
                native_library.check_windows_load(Path("C:/lib/dir/vunit_python_bridge.dll"))

    def test_loaded_library_is_unloaded_again(self):
        kernel32 = mock.Mock()
        with (
            mock.patch("ctypes.CDLL") as cdll_mock,
            mock.patch("ctypes.windll", mock.Mock(kernel32=kernel32), create=True),
        ):
            # A handle above the range of a C int, as 64-bit DLL handles are: FreeLibrary must get
            # it as a pointer, a C int would truncate it
            cdll_mock.return_value._handle = 2**32 + 0x1000
            path = Path("C:/lib/dir/vunit_python_bridge.dll")
            self.assertEqual(native_library.check_windows_load(path), path)
        cdll_mock.assert_called_once_with(str(path), winmode=0)
        self.assertEqual(kernel32.FreeLibrary.call_args.args[0].value, 2**32 + 0x1000)


class TestWindowsDllSelection(unittest.TestCase):
    """
    Windows prebuilt-DLL selection logic. Testable on any platform since it
    is pure logic + file copying, gated only by explicit patches here (never
    by sys.platform inside these helper functions themselves).
    """

    def test_windows_dll_name_for_supported_versions(self):
        for minor in range(10, 16):
            with mock.patch("sys.version_info", (3, minor)):
                self.assertEqual(native_library.windows_dll_name(), f"vunit_python_bridge-cp3{minor}-win_amd64.dll")

    def _prepare(self, tempdir, dll_bytes, version_info=(3, 12)):
        binary_path = tempdir / "bin"
        binary_path.mkdir(exist_ok=True)
        with mock.patch("sys.version_info", version_info):
            (binary_path / native_library.windows_dll_name()).write_bytes(dll_bytes)
        root = tempdir / "root"
        with (
            mock.patch("vunit_python_bridge.native_library.BINARY_PATH", binary_path),
            mock.patch("sys.version_info", version_info),
            mock.patch("vunit_python_bridge.native_library.sysconfig.get_platform", return_value="win-amd64"),
            mock.patch("subprocess.run") as run_mock,
            mock.patch("shutil.which") as which_mock,
        ):
            target = native_library._prepare_windows_library(root)  # pylint: disable=protected-access
        run_mock.assert_not_called()
        which_mock.assert_not_called()
        return target

    def test_copies_selected_dll_as_vunit_python_bridge_dll(self):
        with create_tempdir() as tempdir:
            target = self._prepare(tempdir, b"fake-dll-content")
            self.assertEqual(target.name, "vunit_python_bridge.dll")
            self.assertEqual(target.read_bytes(), b"fake-dll-content")

    def test_reuses_existing_file_when_content_unchanged(self):
        with create_tempdir() as tempdir:
            first = self._prepare(tempdir, b"same-content")
            mtime_before = first.stat().st_mtime_ns
            second = self._prepare(tempdir, b"same-content")
            self.assertEqual(first, second)
            self.assertEqual(second.stat().st_mtime_ns, mtime_before)

    def test_new_directory_when_content_changes(self):
        with create_tempdir() as tempdir:
            first = self._prepare(tempdir, b"version-one")
            second = self._prepare(tempdir, b"version-two")
            self.assertNotEqual(first.parent, second.parent)

    def test_missing_dll_for_running_version_builds_with_gcc(self):
        with create_tempdir() as tempdir:
            binary_path = tempdir / "bin"
            binary_path.mkdir()
            root = tempdir / "root"
            with (
                mock.patch("vunit_python_bridge.native_library.BINARY_PATH", binary_path),
                mock.patch("vunit_python_bridge.native_library.sysconfig.get_platform", return_value="win-amd64"),
                mock.patch.object(native_library, "_build_windows_library", return_value=Path("built.dll")) as build,
            ):
                self.assertEqual(
                    native_library._prepare_windows_library(root), Path("built.dll")  # pylint: disable=protected-access
                )
            build.assert_called_once_with(root, None, None)

    def test_non_win_amd64_platform_raises(self):
        with mock.patch("vunit_python_bridge.native_library.sysconfig.get_platform", return_value="mingw"):
            with self.assertRaisesRegex(RuntimeError, "64-bit"):
                native_library._prepare_windows_library(Path("root"))  # pylint: disable=protected-access


class TestWindowsGccBuild(unittest.TestCase):
    """
    Compiler lookup and gcc builds on Windows, testable on any platform with the lookups patched.
    """

    @staticmethod
    def _touch(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        return path

    def test_windows_gcc_prefers_cc_then_bundled_then_path(self):
        with create_tempdir() as tempdir:
            prefix = tempdir / "questa" / "win64"
            with mock.patch.dict(os.environ, {"CC": "my-gcc -m64"}):
                self.assertEqual(native_library.windows_gcc(prefix), ["my-gcc", "-m64"])
            with (
                mock.patch.dict(os.environ, {"CC": ""}),
                mock.patch("shutil.which", return_value="C:/mingw/bin/gcc.exe"),
            ):
                self.assertEqual(native_library.windows_gcc(prefix), ["C:/mingw/bin/gcc.exe"])
                self.assertEqual(native_library.windows_gcc(None), ["C:/mingw/bin/gcc.exe"])
                questa_gcc = self._touch(tempdir / "questa" / "gcc-7.4.0-mingw64vc16" / "bin" / "gcc.exe")
                self.assertEqual(native_library.windows_gcc(prefix), [str(questa_gcc)])
                riviera_prefix = tempdir / "riviera" / "bin"
                riviera_gcc = self._touch(tempdir / "riviera" / "mingw" / "bin" / "gcc.exe")
                self.assertEqual(native_library.windows_gcc(riviera_prefix), [str(riviera_gcc)])
            with mock.patch.dict(os.environ, {"CC": ""}), mock.patch("shutil.which", return_value=None):
                self.assertIsNone(native_library.windows_gcc(tempdir / "none" / "bin"))

    def test_build_without_gcc_raises_actionable_error(self):
        with mock.patch.object(native_library, "windows_gcc", return_value=None):
            with self.assertRaisesRegex(native_library.PythonBridgeError, "MinGW-w64.*PATH.*CC"):
                native_library._build_windows_library(
                    Path("root"), Path("questa/win64"), "fli"
                )  # pylint: disable=protected-access

    def _build_cmd(self, tempdir, simulator_prefix):
        with (
            mock.patch.object(native_library, "windows_gcc", return_value=["gcc"]),
            mock.patch.object(native_library, "python_dev_paths", return_value=("C:/Py/include", Path("C:/Py/libs"))),
            mock.patch.object(native_library, "_fli_include_dir", return_value="C:/questa/include"),
            mock.patch.object(native_library, "compile_library", side_effect=lambda cmd, tmp, target: target) as build,
        ):
            target = native_library._build_windows_library(
                tempdir, simulator_prefix, "fli" if simulator_prefix else None
            )  # pylint: disable=protected-access
        return target, build.call_args[0][0]

    def test_fli_build_adds_front_end_and_mtipli(self):
        with create_tempdir() as tempdir:
            target, cmd = self._build_cmd(tempdir, tempdir / "questa" / "win64")
        self.assertEqual(target.name, "vunit_python_bridge_fli.dll")
        self.assertIn("-lmtipli", cmd)
        self.assertIn("-IC:/questa/include", cmd)
        self.assertIn(str(native_library.NATIVE_PATH / "fli.c"), cmd)
        self.assertIn(f"-lpython{sys.version_info[0]}{sys.version_info[1]}", cmd)

    def test_vhpidirect_build_has_no_fli_parts(self):
        with create_tempdir() as tempdir:
            target, cmd = self._build_cmd(tempdir, None)
        self.assertEqual(target.name, "vunit_python_bridge.dll")
        self.assertNotIn("-lmtipli", cmd)
        self.assertNotIn(str(native_library.NATIVE_PATH / "fli.c"), cmd)
        self.assertIn("-IC:/Py/include", cmd)

    def test_python_dev_paths_use_the_base_installation(self):
        # A virtual environment has neither include nor libs next to its python.exe
        with create_tempdir() as tempdir:
            include = self._touch(tempdir / "base" / "Include" / "Python.h").parent
            with (
                mock.patch("sys.platform", "win32"),
                mock.patch("sys.base_prefix", str(tempdir / "base")),
                mock.patch("sys.executable", str(tempdir / "venv" / "Scripts" / "python.exe")),
                mock.patch.object(native_library.sysconfig, "get_paths", return_value={"include": str(include)}),
            ):
                self.assertEqual(native_library.python_dev_paths(), (str(include), tempdir / "base" / "libs"))

    def test_add_python_dll_to_path_appends_once(self):
        with (
            mock.patch.object(native_library, "windows_python_dll", return_value=os.path.join("pydir", "python3.dll")),
            mock.patch.dict(os.environ, {"PATH": "first"}),
        ):
            native_library.add_python_dll_to_path()
            native_library.add_python_dll_to_path()
            self.assertEqual(os.environ["PATH"], os.pathsep.join(["first", "pydir"]))


class TestWindows64Bit(unittest.TestCase):
    """
    Python and the simulator must be 64-bit x86 on Windows. Testable on any platform with the
    platform patched and fake executables carrying only a DOS and PE header.
    """

    @staticmethod
    def _write_executable(path, machine):
        header = bytearray(0x100)
        header[0:2] = b"MZ"
        header[0x3C:0x40] = (0x80).to_bytes(4, "little")
        header[0x80:0x84] = b"PE\0\0"
        header[0x84:0x86] = machine.to_bytes(2, "little")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(header))

    def _check(self, simulator_name, simulator_prefix):
        with (
            mock.patch("sys.platform", "win32"),
            mock.patch.object(native_library.sysconfig, "get_platform", return_value="win-amd64"),
            mock.patch.dict(os.environ),
        ):
            os.environ.pop("GHDL", None)
            native_library.check_windows_64bit_simulator(simulator_name, simulator_prefix)

    def test_pe_machine(self):
        with create_tempdir() as tempdir:
            self._write_executable(tempdir / "x64.exe", 0x8664)
            (tempdir / "text.exe").write_bytes(b"not an executable")
            self.assertEqual(native_library.pe_machine(tempdir / "x64.exe"), 0x8664)
            self.assertIsNone(native_library.pe_machine(tempdir / "text.exe"))
            self.assertIsNone(native_library.pe_machine(tempdir / "missing.exe"))

    def test_accepts_x64_and_unreadable_simulators(self):
        with create_tempdir() as tempdir:
            self._write_executable(tempdir / "x64" / "ghdl.exe", 0x8664)
            self._check("ghdl", str(tempdir / "x64"))
            self._check("ghdl", str(tempdir / "missing"))
            self._check("ghdl", None)

    def test_rejects_32_bit_and_arm64_simulators(self):
        with create_tempdir() as tempdir:
            for machine, kind in ((0x014C, "32-bit x86"), (0xAA64, "ARM64")):
                self._write_executable(tempdir / kind / "ghdl.exe", machine)
                with self.assertRaisesRegex(native_library.PythonBridgeError, f"64-bit.*ghdl.exe is {kind}"):
                    self._check("ghdl", str(tempdir / kind))

    def test_vsim_is_checked_for_questa(self):
        with create_tempdir() as tempdir:
            self._write_executable(tempdir / "vsim.exe", 0x014C)
            with self.assertRaisesRegex(native_library.PythonBridgeError, "vsim.exe is 32-bit x86"):
                self._check("modelsim", str(tempdir))

    def test_the_executable_of_a_simulator_package_is_not_checked(self):
        with create_tempdir() as tempdir:
            for name in ("pkgsim.exe", "vsim.exe"):
                self._write_executable(tempdir / name, 0x014C)
            self._check("pkgsim", str(tempdir))

    def test_not_checked_outside_windows(self):
        with create_tempdir() as tempdir:
            self._write_executable(tempdir / "ghdl.exe", 0x014C)
            with mock.patch("sys.platform", "linux"):
                native_library.check_windows_64bit_simulator("ghdl", str(tempdir))

    def test_rejects_32_bit_python(self):
        with (
            mock.patch("sys.platform", "win32"),
            mock.patch.object(native_library.sysconfig, "get_platform", return_value="win32"),
        ):
            with self.assertRaisesRegex(native_library.PythonBridgeError, "64-bit .*CPython"):
                native_library.check_windows_64bit_simulator("ghdl", None)


class TestSimulatorHooks(unittest.TestCase):
    """
    The hooks registered with the package context: what NVC, GHDL and Questa/ModelSim
    are given for a simulation of the project.
    """

    config_file = Path("/out/python_bridge/vunit_python_bridge.cfg")

    def test_every_simulator_is_told_where_the_configuration_is(self):
        hooks = self._hooks(Path("/some/dir/libvunit_python_bridge.so"))
        for simulator in ("nvc", "ghdl", "modelsim"):
            env = {"KEPT": "1"}
            result = hooks[simulator]["run_env"](self._ghdl("mcode"), env)
            self.assertEqual(result[simulator_hooks.CONFIG_FILE_VARIABLE], str(self.config_file), simulator)
            self.assertEqual(result["KEPT"], "1")
            self.assertEqual(env, {"KEPT": "1"})

    def _hooks(self, library_file):
        bridge = bridge_setup.PythonBridge(library_file=library_file, config_file=self.config_file, vhdl_files=[])
        context = _FakeContext(None, Path("/out"), Path("/run.py"))
        simulator_hooks.register(context, bridge, bridge_setup.bridge_simulators())
        return context.hooks

    @staticmethod
    def _ghdl(backend):
        """
        A GHDL interface as a hook gets it: it knows its own backend.
        """
        simulator = mock.Mock()
        simulator.backend = backend
        return simulator

    @staticmethod
    def _questa(prefix="/questa/bin", help_output=f"{simulator_hooks.NO_AUTO_LD_LIBRARY_PATH} Disable it"):
        """
        A Questa/ModelSim interface and the vsim help output the hook asks it for.
        """
        simulator = mock.Mock()
        simulator.prefix = prefix
        simulator.get_env.return_value = None
        return simulator, mock.patch(
            "vunit_python_bridge.simulator_hooks.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout=help_output, stderr=""),
        )

    def test_nvc_loads_the_library_at_run_time(self):
        library_file = Path("/some/dir/libvunit_python_bridge.so")
        hooks = self._hooks(library_file)
        self.assertEqual(hooks["nvc"]["run_flags"](mock.Mock()), [f"--load={library_file!s}"])
        # NVC dlopen()s the library itself, nothing to do at elaboration
        self.assertIsNone(hooks["nvc"]["elab_flags"])

    def test_ghdl_elab_flags_empty_for_mcode_and_jit(self):
        hooks = self._hooks(Path("/some/dir/libvunit_python_bridge.so"))
        for backend in ("mcode", "llvm-jit"):
            self.assertEqual(hooks["ghdl"]["elab_flags"](self._ghdl(backend)), [], backend)

    def test_ghdl_elab_flags_for_linking_backends(self):
        bridge_dir = Path("/some/dir")
        hooks = self._hooks(bridge_dir / "libvunit_python_bridge.so")
        for backend in ("llvm", "gcc"):
            self.assertEqual(
                hooks["ghdl"]["elab_flags"](self._ghdl(backend)),
                [f"-Wl,-L{bridge_dir!s}", f"-Wl,-Wl,-rpath,{bridge_dir!s}"],
                backend,
            )

    def test_ghdl_run_env_prepends_ld_library_path_without_mutating_input(self):
        bridge_dir = Path("/some/dir")
        hooks = self._hooks(bridge_dir / "libvunit_python_bridge.so")
        env = {"LD_LIBRARY_PATH": "/existing/path"}
        with mock.patch("vunit_python_bridge.simulator_hooks.sys.platform", "linux"):
            result = hooks["ghdl"]["run_env"](mock.Mock(), env)
        self.assertEqual(result["LD_LIBRARY_PATH"], str(bridge_dir) + os.pathsep + "/existing/path")
        # Input must not be mutated.
        self.assertEqual(env, {"LD_LIBRARY_PATH": "/existing/path"})
        self.assertIsNot(result, env)

    def test_ghdl_run_env_uses_dyld_library_path_on_macos(self):
        bridge_dir = Path("/some/dir")
        hooks = self._hooks(bridge_dir / "libvunit_python_bridge.so")
        with mock.patch("vunit_python_bridge.simulator_hooks.sys.platform", "darwin"):
            result = hooks["ghdl"]["run_env"](mock.Mock(), {})
        self.assertEqual(result["DYLD_LIBRARY_PATH"], str(bridge_dir))

    def test_ghdl_run_env_uses_path_variable_on_windows(self):
        bridge_dir = Path("/some/dir")
        hooks = self._hooks(bridge_dir / "vunit_python_bridge.dll")
        with mock.patch("vunit_python_bridge.simulator_hooks.sys.platform", "win32"):
            result = hooks["ghdl"]["run_env"](mock.Mock(), {})
        self.assertEqual(result["PATH"], str(bridge_dir))
        self.assertNotIn("LD_LIBRARY_PATH", result)

    def test_modelsim_gets_no_run_flags(self):
        # -noautoldlibpath is only honoured on the command line of the vsim process
        # VUnit starts, which is what process_flags extends.
        hooks = self._hooks(Path("/some/dir/libvunit_python_bridge_fli.so"))
        self.assertIsNone(hooks["modelsim"]["run_flags"])
        self.assertIsNone(hooks["modelsim"]["elab_flags"])

    def test_modelsim_process_flags_disable_the_bundled_cxx_runtime_on_linux(self):
        hooks = self._hooks(Path("/some/dir/libvunit_python_bridge_fli.so"))
        simulator, help_patch = self._questa()
        with mock.patch("vunit_python_bridge.simulator_hooks.sys.platform", "linux"), help_patch as run:
            self.assertEqual(hooks["modelsim"]["process_flags"](simulator), ["-noautoldlibpath"])
            # The answer of an installation is remembered, vsim is only asked once.
            self.assertEqual(hooks["modelsim"]["process_flags"](simulator), ["-noautoldlibpath"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args[0][0][0], str(Path("/questa/bin/vsim")))

    def test_modelsim_process_flags_empty_when_vsim_does_not_know_the_flag(self):
        hooks = self._hooks(Path("/some/dir/libvunit_python_bridge_fli.so"))
        simulator, help_patch = self._questa(help_output="-nothing -of -interest")
        with mock.patch("vunit_python_bridge.simulator_hooks.sys.platform", "linux"), help_patch:
            self.assertEqual(hooks["modelsim"]["process_flags"](simulator), [])

    def test_modelsim_process_flags_kept_when_vsim_cannot_be_asked(self):
        hooks = self._hooks(Path("/some/dir/libvunit_python_bridge_fli.so"))
        simulator, _ = self._questa()
        no_vsim = mock.patch("vunit_python_bridge.simulator_hooks.subprocess.run", side_effect=OSError("no vsim"))
        with mock.patch("vunit_python_bridge.simulator_hooks.sys.platform", "linux"), no_vsim:
            self.assertEqual(hooks["modelsim"]["process_flags"](simulator), ["-noautoldlibpath"])

    def test_modelsim_process_flags_empty_on_windows(self):
        hooks = self._hooks(Path("/some/dir/vunit_python_bridge_fli.dll"))
        simulator, help_patch = self._questa()
        with mock.patch("vunit_python_bridge.simulator_hooks.sys.platform", "win32"), help_patch as run:
            self.assertEqual(hooks["modelsim"]["process_flags"](simulator), [])
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
