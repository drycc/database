"""Guardrails for fail-fast image builds and contributor build instructions."""

import os
from pathlib import Path
import re
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
README = ROOT / "README.md"


def _main_run():
    source = DOCKERFILE.read_text(encoding="utf-8")
    match = re.search(r"^RUN\s+(.*?)(?=^\S|\Z)", source, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError("Dockerfile has no RUN instruction")
    return match.group(1).strip()


class DockerfileTests(unittest.TestCase):
    def test_run_enables_fail_fast_shell_options_before_installation(self):
        run = _main_run()

        self.assertTrue(
            run.startswith("set -ex; "),
            "the main RUN must enable failure propagation and tracing before installation",
        )
        self.assertNotIn("set -u", run, "nounset breaks existing stack profiles")
        self.assertNotIn("set -eux", run, "nounset breaks existing stack profiles")

    def _assert_unbroken_and_chain(self, run):
        continued = re.sub(r"\\\n", " ", run)

        self.assertNotIn("\n", continued, "RUN contains an uncontinued command line")
        self.assertIn(" && ", continued, "RUN does not contain an && command chain")
        self.assertEqual(
            continued.count(";"),
            1,
            "only the separator after set -ex may break the && command chain",
        )
        self.assertRegex(
            continued,
            r"\Aset -ex; [^&;|\r\n]+(?: && [^&;|\r\n]+)+\Z",
            "RUN may use only the initial set -ex; separator and && between commands",
        )

    def test_run_uses_one_unbroken_and_chain(self):
        self._assert_unbroken_and_chain(_main_run())

    def test_stack_profiles_expand_unset_paths_and_failures_propagate(self):
        """Unset profile paths are empty, and a later failure still stops the shell."""
        shell_options = _main_run().split(";", 1)[0]
        environment = os.environ.copy()
        environment.pop("DRYCC_TEST_UNSET_PATH", None)
        completed = subprocess.run(
            [
                "/bin/sh",
                "-c",
                f'''{shell_options}
profile_path="${{DRYCC_TEST_UNSET_PATH}}"
test -z "$profile_path"
false
exit 23
''',
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(
            completed.returncode,
            1,
            "an unset path must expand as empty and false must stop the shell: "
            f"{completed.stderr}",
        )

    def test_chain_assertion_rejects_or_true(self):
        with self.assertRaises(AssertionError):
            self._assert_unbroken_and_chain(
                "set -ex; install-packages vim && install-stack python 3 || true"
            )

    def test_chain_assertion_rejects_standalone_ampersand(self):
        with self.assertRaises(AssertionError):
            self._assert_unbroken_and_chain(
                "set -ex; install-packages vim && install-stack python 3 & "
                "apt-get clean -y"
            )

    def test_chain_assertion_rejects_extra_semicolon(self):
        with self.assertRaises(AssertionError):
            self._assert_unbroken_and_chain(
                "set -ex; install-packages vim && install-stack python 3; "
                "apt-get clean -y"
            )

    def _assert_fail_fast_not_disabled(self, run):
        self.assertNotIn("set +ex", run)
        self.assertNotIn("set +eux", run)

    def test_run_does_not_disable_fail_fast_shell_options(self):
        self._assert_fail_fast_not_disabled(_main_run())

    def test_fail_fast_guard_rejects_both_legacy_disable_forms(self):
        for option in ("set +ex", "set +eux"):
            with self.subTest(option=option):
                with self.assertRaises(AssertionError):
                    self._assert_fail_fast_not_disabled(
                        f"set -ex; install-packages vim && {option}"
                    )

    def test_pip_install_does_not_hide_standard_error(self):
        run = _main_run()

        self.assertIsNone(
            re.search(r"pip3\s+install[^&;]*2>/dev/null", run),
            "pip stderr must remain visible when an installation fails",
        )

    def test_postgresql_version_is_a_build_arg_with_18_6_default(self):
        source = DOCKERFILE.read_text(encoding="utf-8")

        self.assertIn('ARG PG_MAJOR="18"', source)
        self.assertIn('ARG PG_MINOR="6"', source)
        self.assertIn('PG_MAJOR="${PG_MAJOR}"', source)
        self.assertIn('PG_MINOR="${PG_MINOR}"', source)
        self.assertIn("install-stack postgresql $PG_MAJOR.$PG_MINOR", _main_run())

    def test_optional_preloaded_stack_cache_supports_offline_upgrade_e2e(self):
        source = DOCKERFILE.read_text(encoding="utf-8")

        self.assertIn('ARG PRELOAD_STACK_VERSION=""', source)
        self.assertIn("/tmp/drycc/stack/cache", source)
        self.assertIn("postgresql-${PRELOAD_STACK_VERSION}", source)

    def test_walg_is_installed_at_fixed_version(self):
        source = DOCKERFILE.read_text(encoding="utf-8")

        self.assertIn('WALG_VERSION="3.0.11"', source)
        self.assertIn("install-stack wal-g $WALG_VERSION", _main_run())

    def test_patroni_is_installed_at_fixed_version(self):
        self.assertIn("patroni[kubernetes]==4.1.5", _main_run())

    def test_rclone_version_and_installation_are_removed(self):
        source = DOCKERFILE.read_text(encoding="utf-8")

        self.assertNotIn("S3_RCLONE_VERSION", source)
        self.assertNotRegex(
            _main_run(), r"\binstall-(?:stack|packages)[^&;]*\brclone\b"
        )


class ReadmeTests(unittest.TestCase):
    def setUp(self):
        self.readme = README.read_text(encoding="utf-8")

    def test_repository_links_use_the_canonical_database_project(self):
        self.assertIn(
            "[issues]: https://github.com/drycc/database/issues", self.readme
        )
        self.assertIn("[prs]: https://github.com/drycc/database/pulls", self.readme)
        self.assertIn(
            "https://github.com/drycc/database/blob/main/Makefile", self.readme
        )
        self.assertNotIn("github.com/drycc/postgres", self.readme)

    def test_image_name_and_version_defaults_are_documented(self):
        self.assertIn("`SHORT_NAME=database`", self.readme)
        self.assertIn("`VERSION=git-<short-sha>`", self.readme)

    def test_registry_example_uses_makefile_supplied_separator(self):
        self.assertIn("export DRYCC_REGISTRY=example.com\n", self.readme)
        self.assertNotIn("export DRYCC_REGISTRY=example.com/", self.readme)
        self.assertIn("example.com/arschles/database:devel", self.readme)
        self.assertRegex(self.readme, r"Makefile[^\n]*supplies the separator")

    def test_codename_and_dev_registry_are_documented(self):
        self.assertIn("`CODENAME`", self.readme)
        self.assertIn("`DEV_REGISTRY`", self.readme)

    def test_stale_test_and_end_to_end_links_are_removed(self):
        self.assertNotIn("github.com/drycc/workflow-e2e", self.readme)
        self.assertNotIn("contrib/ci/test.sh", self.readme)


if __name__ == "__main__":
    unittest.main()
