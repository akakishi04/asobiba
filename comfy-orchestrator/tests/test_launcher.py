"""Offline tests for the GUI dependency launcher."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import tomllib
import unittest
from unittest.mock import patch

from comfy_orchestrator import launcher


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.output = StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.deps = {dep.name: dep for dep in launcher.DEPENDENCIES}

    def test_requirements_match_project_extras(self):
        project = Path(__file__).resolve().parents[1] / "pyproject.toml"
        extras = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["optional-dependencies"]
        for group in launcher.GROUPS:
            self.assertEqual(set(extras[group]), {
                dep.requirement for dep in launcher.DEPENDENCIES if dep.group == group
            })

    def test_version_constraints(self):
        for name, version, valid in (
            ("toon-format", "1.2.0", True),
            ("toon-format", "1.2.1", False),
            ("toon-format", "1.2.0rc1", False),
            ("jsonschema", "4.9.0", False),
            ("jsonschema", "4.23.0", True),
            ("jsonschema", "4.26.1", True),
            ("jsonschema", "5.0.0", False),
            ("Pillow", "9.5.0", False),
            ("Pillow", "10.0.0", True),
            ("tkinterdnd2", "0.6.0", False),
            ("tkinterdnd2", "0.6.1", True),
            ("python-vlc", "3.0.21203", True),
            ("python-vlc", "4.0.0", False),
        ):
            with self.subTest(name=name, version=version):
                self.assertEqual(launcher.version_ok(self.deps[name], version), valid)

    def test_all_satisfied_no_pip(self):
        with patch.object(launcher, "probe", return_value=(True, "installed")), \
             patch.object(launcher, "ensure_pip") as pip, \
             patch.object(launcher, "install_group") as install:
            self.assertEqual(launcher.prepare_dependencies(), ())
        pip.assert_not_called()
        install.assert_not_called()
        self.assertIn("no downloads needed", self.output.getvalue())

    def test_only_missing_dependencies_and_independent_groups(self):
        seen = {}
        missing_names = {"toon-format", "Pillow", "python-vlc"}

        def probe(dep):
            seen[dep.name] = seen.get(dep.name, 0) + 1
            # toon remains unavailable even after the installation attempt.
            ok = dep.name not in missing_names or (seen[dep.name] > 1 and dep.name != "toon-format")
            return ok, "installed" if ok else "not installed"

        with patch.object(launcher, "probe", side_effect=probe), \
             patch.object(launcher, "ensure_pip", return_value=True), \
             patch.object(launcher, "install_group", side_effect=[1, 0, 0]) as install:
            result = launcher.prepare_dependencies()

        self.assertEqual(result, (self.deps["toon-format"],))
        self.assertEqual([[d.name for d in call.args[0]] for call in install.call_args_list],
                         [["toon-format"], ["Pillow"], ["python-vlc"]])
        self.assertEqual(seen["jsonschema"], 1)
        self.assertEqual(seen["Pillow"], 2)

    def test_no_install_and_pip_unavailable(self):
        with patch.object(launcher, "probe", return_value=(False, "not installed")), \
             patch.object(launcher, "ensure_pip", return_value=False) as pip, \
             patch.object(launcher, "install_group") as install:
            self.assertEqual(launcher.prepare_dependencies(install=False), launcher.DEPENDENCIES)
            pip.assert_not_called()
            self.assertEqual(launcher.prepare_dependencies(), launcher.DEPENDENCIES)
            pip.assert_called_once()
            install.assert_not_called()

    def test_pip_command_is_wheel_only_same_interpreter(self):
        with patch.object(launcher, "_run", return_value=0) as run:
            self.assertEqual(launcher.install_group([self.deps["toon-format"]]), 0)
        args = run.call_args.args[0]
        self.assertEqual(args[:3], [sys.executable, "-m", "pip"])
        self.assertIn("--only-binary=:all:", args)
        self.assertIn("https://pypi.org/simple", args)
        self.assertIn("toon-format==1.2.0", args)
        self.assertNotIn("--upgrade", args)
        self.assertNotIn("--force-reinstall", args)
        self.assertNotIn("Pillow", args)

    def test_probe_uses_fresh_same_interpreter(self):
        with patch.object(launcher, "_capture", return_value=(True, "1.2.0")) as capture:
            self.assertEqual(launcher.probe(self.deps["toon-format"]), (True, "1.2.0"))
        args = capture.call_args.args[0]
        self.assertEqual(args[0], sys.executable)
        self.assertEqual(args[-1], "toon-format")
        self.assertIn("_probe", args[2])

    def test_launcher_modes_and_optional_failure(self):
        for argv, install, launches, expected in (
            ([], True, True, 0),
            (["--no-install"], False, True, 0),
            (["--check-only"], False, False, 1),
            (["--prepare-only"], True, False, 1),
        ):
            with self.subTest(argv=argv), \
                 patch.object(launcher, "_capture", return_value=(True, "8.6")), \
                 patch.object(launcher, "prepare_dependencies",
                              return_value=(self.deps["toon-format"],)) as prepare, \
                 patch.object(launcher, "check_native"), \
                 patch.object(launcher, "_run", return_value=0) as run:
                self.assertEqual(launcher.main(argv), expected)
                prepare.assert_called_once_with(install=install)
                if launches:
                    run.assert_called_once_with([sys.executable, "-m", "comfy_orchestrator.gui"])
                else:
                    run.assert_not_called()

    def test_tk_unavailable_fails_before_installing(self):
        with patch.object(launcher, "_capture", return_value=(False, "no tkinter")), \
             patch.object(launcher, "prepare_dependencies") as prepare, \
             patch.object(launcher, "_run") as run:
            self.assertEqual(launcher.main([]), 1)
            prepare.assert_not_called()
            run.assert_not_called()

    def test_native_checks_are_read_only(self):
        with patch.object(launcher, "sys") as system, \
             patch.object(launcher.shutil, "which", return_value=None), \
             patch.object(launcher, "_capture", return_value=(False, "missing VLC")), \
             patch.object(launcher, "_run") as run:
            system.platform = "win32"
            system.executable = sys.executable
            launcher.check_native(())
            run.assert_not_called()
        self.assertIn("FFmpeg / FFprobe missing", self.output.getvalue())
        self.assertIn("Native VLC unavailable", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
