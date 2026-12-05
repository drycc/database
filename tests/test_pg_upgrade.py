"""Executable checks for the PostgreSQL major-version upgrade helpers."""

import json
from pathlib import Path
import tempfile
import unittest

from tests.script_helpers import FakeBin, run_script


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PG_UPGRADE = PROJECT_ROOT / "rootfs/usr/share/scripts/pg-upgrade"
DETECT = PG_UPGRADE / "detect.sh"
PREPARE = PG_UPGRADE / "prepare.sh"
RUN = PG_UPGRADE / "run.sh"


def _write_version(root: Path, major: str, value: str | None = None):
    data_dir = root / major
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "PG_VERSION").write_text(value if value is not None else major, encoding="utf-8")
    return data_dir


class DetectTests(unittest.TestCase):
    def detect(self, root: Path, target: str = "19"):
        return run_script(
            DETECT,
            env={
                "PGDATA_ROOT": str(root),
                "TARGET_PG_MAJOR": target,
            },
        )

    def test_reports_upgrade_required_when_only_older_data_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_version(root, "18")

            completed = self.detect(root)

        self.assertEqual(completed.returncode, 10, completed.stderr)
        self.assertIn("action=upgrade", completed.stdout)
        self.assertIn("source_major=18", completed.stdout)
        self.assertIn("source_dir=", completed.stdout)
        self.assertIn("target_major=19", completed.stdout)

    def test_reports_no_action_for_an_empty_data_root(self):
        with tempfile.TemporaryDirectory() as directory:
            completed = self.detect(Path(directory))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("action=none", completed.stdout)

    def test_reports_no_action_when_target_data_already_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_version(root, "19")

            completed = self.detect(root)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("action=none", completed.stdout)

    def test_rejects_multiple_old_data_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_version(root, "17")
            _write_version(root, "18")

            completed = self.detect(root)

        self.assertEqual(completed.returncode, 20, completed.stderr)
        self.assertIn("multiple PostgreSQL data directories", completed.stderr)

    def test_rejects_a_downgrade_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_version(root, "19")

            completed = self.detect(root, target="18")

        self.assertEqual(completed.returncode, 21, completed.stderr)
        self.assertIn("downgrade", completed.stderr)

    def test_rejects_a_partial_target_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_version(root, "18")
            (root / "19").mkdir()

            completed = self.detect(root)

        self.assertEqual(completed.returncode, 20, completed.stderr)
        self.assertIn("target data directory is incomplete", completed.stderr)

    def test_rejects_a_malformed_version_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_version(root, "18", "eighteen")

            completed = self.detect(root)

        self.assertEqual(completed.returncode, 20, completed.stderr)
        self.assertIn("invalid PostgreSQL major", completed.stderr)


class PrepareTests(unittest.TestCase):
    def prepare(self, root: Path, fake_bin: FakeBin, install_root: Path, target: str = "19"):
        return run_script(
            PREPARE,
            env={
                "PGDATA_ROOT": str(root),
                "TARGET_PG_MAJOR": target,
                "OLD_INSTALL_DIR": str(install_root),
            },
            fake_bin=fake_bin,
        )

    def test_noop_when_no_upgrade_is_required(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_version(root, "19")
            install_root = root / "upgrade-old"
            with FakeBin() as fake_bin:
                completed = self.prepare(root, fake_bin, install_root)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("action=none", completed.stdout)
        self.assertFalse(install_root.exists())

    def test_installs_the_source_major_and_copies_its_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = _write_version(root, "18")
            install_root = root / "upgrade-old"
            old_bin = root / "old/bin"
            old_lib = root / "old/lib"
            old_share = root / "old/share"
            for path in (old_bin, old_lib, old_share):
                path.mkdir(parents=True)
            (old_bin / "postgres").write_text("binary", encoding="utf-8")
            old_controldata = old_bin / "pg_controldata"
            old_controldata.write_text(
                "#!/bin/sh\nprintf 'Database cluster state:               shut down\\n'\n",
                encoding="utf-8",
            )
            old_controldata.chmod(0o755)
            (old_lib / "pg_stat_statements.so").write_text("library", encoding="utf-8")
            (old_share / "postgresql.conf.sample").write_text("sample", encoding="utf-8")

            with FakeBin() as fake_bin:
                fake_bin.add(
                    "install-stack",
                    "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$FAKE_INSTALL_LOG\"\n",
                )
                fake_bin.add(
                    "init-stack",
                    "#!/bin/bash\nexport FAKE_STACK_PROFILE=\"$UNSET_STACK_VAR\"\n",
                )
                fake_bin.add(
                    "pg_config",
                    """#!/bin/sh
case "$1" in
  --bindir) printf '%s\\n' "$FAKE_OLD_BIN" ;;
  --pkglibdir) printf '%s\\n' "$FAKE_OLD_LIB" ;;
  --sharedir) printf '%s\\n' "$FAKE_OLD_SHARE" ;;
  *) exit 1 ;;
esac
""",
                )
                completed = run_script(
                    PREPARE,
                    env={
                        "PGDATA_ROOT": str(root),
                        "TARGET_PG_MAJOR": "19",
                        "SOURCE_PG_MINOR": "6",
                        "OLD_INSTALL_DIR": str(install_root),
                        "FAKE_INSTALL_LOG": str(root / "install.log"),
                        "FAKE_OLD_BIN": str(old_bin),
                        "FAKE_OLD_LIB": str(old_lib),
                        "FAKE_OLD_SHARE": str(old_share),
                    },
                    fake_bin=fake_bin,
                )

            install_log = (root / "install.log").read_text(encoding="utf-8")
            installed = (install_root / str(old_bin).lstrip("/") / "postgres").exists()
            installed_library = (
                install_root / str(old_lib).lstrip("/") / "pg_stat_statements.so"
            ).exists()
            bindir_file = (install_root / "bindir.txt").read_text(encoding="utf-8").strip()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("postgresql 18.6", install_log)
        self.assertTrue(installed)
        self.assertTrue(installed_library)
        self.assertTrue(bindir_file.endswith(str(old_bin).lstrip("/")))


def test_requires_the_source_minor_before_installing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_version(root, "18")
            with FakeBin() as fake_bin:
                completed = run_script(
                    PREPARE,
                    env={
                        "PGDATA_ROOT": str(root),
                        "TARGET_PG_MAJOR": "19",
                        "OLD_INSTALL_DIR": str(root / "upgrade-old"),
                    },
                    fake_bin=fake_bin,
                )

        self.assertEqual(completed.returncode, 30, completed.stderr)
        self.assertIn("SOURCE_PG_MINOR", completed.stderr)


class RunTests(unittest.TestCase):
    def test_runs_check_then_link_with_detected_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = _write_version(root, "18")
            target_dir = root / "19"
            old_install = root / "upgrade-old"
            old_bin = old_install / "postgresql/18/bin"
            old_bin.mkdir(parents=True)
            old_controldata = old_bin / "pg_controldata"
            old_controldata.write_text(
                """#!/bin/sh
printf 'Database cluster state:               shut down\\n'
printf 'Bytes per WAL segment:               16777216\\n'
printf 'Data page checksum version:          1\\n'
""",
                encoding="utf-8",
            )
            old_controldata.chmod(0o755)
            (old_install / "bindir.txt").write_text(str(old_bin) + "\n", encoding="utf-8")
            log = root / "pg_upgrade.log"
            initdb_log = root / "initdb.log"

            with FakeBin() as fake_bin:
                fake_bin.add(
                    "pg_config",
                    "#!/bin/sh\nprintf '%s\\n' '/usr/lib/postgresql/19/bin'\n",
                )
                fake_bin.add(
                    "initdb",
                    """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_INITDB_LOG"
while [ "$#" -gt 0 ]; do
  if [ "$1" = "-D" ]; then
    mkdir -p "$2"
    printf '19\\n' > "$2/PG_VERSION"
    shift
  fi
  shift
done
""",
                )
                fake_bin.add(
                    "pg_upgrade",
                    """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_UPGRADE_LOG"
""",
                )
                completed = run_script(
                    RUN,
                    env={
                        "PGDATA_ROOT": str(root),
                        "TARGET_PG_MAJOR": "19",
                        "OLD_INSTALL_DIR": str(old_install),
                        "FAKE_UPGRADE_LOG": str(log),
                        "FAKE_INITDB_LOG": str(initdb_log),
                    },
                    fake_bin=fake_bin,
                )

            calls = log.read_text(encoding="utf-8").splitlines()
            initdb_calls = initdb_log.read_text(encoding="utf-8").splitlines()
            marker_exists = (target_dir / ".upgrade-complete").exists()
            hba_path = old_install.parent / "pg_hba_upgrade.conf"
            hba_exists = hba_path.exists()
            hba_text = hba_path.read_text(encoding="utf-8") if hba_exists else ""

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(initdb_calls), 1)
        self.assertIn(f"-D {target_dir}", initdb_calls[0])
        self.assertIn("--wal-segsize=16", initdb_calls[0])
        self.assertIn("--data-checksums", initdb_calls[0])
        self.assertEqual(len(calls), 2)
        self.assertIn("--check", calls[0])
        self.assertIn(f"--old-datadir {data_dir}", calls[0])
        self.assertIn(f"--new-datadir {target_dir}", calls[0])
        self.assertIn(f"--old-bindir {old_bin}", calls[0])
        self.assertIn("hba_file=", calls[0])
        self.assertIn("local all all trust", hba_text)
        self.assertIn("--link", calls[1])
        self.assertTrue(marker_exists)


if __name__ == "__main__":
    unittest.main()