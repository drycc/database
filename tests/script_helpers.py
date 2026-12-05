"""Dependency-free helpers for executing project shell scripts with fake tools."""

import os
from pathlib import Path
import subprocess
import tempfile


class FakeBin:
    """A temporary directory of fake executables suitable for prepending to PATH."""

    def __init__(self):
        self._temporary_directory = tempfile.TemporaryDirectory(prefix="fake-bin-")
        self.path = Path(self._temporary_directory.name)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._temporary_directory.cleanup()

    def add(self, name, contents):
        """Create an executable from its complete contents, including the shebang."""
        executable = self.path / name
        executable.write_text(contents, encoding="utf-8")
        executable.chmod(0o755)
        return executable

    def prepend_to_path(self, environment):
        """Prepend this directory to a copied or caller-provided environment."""
        current_path = environment.get("PATH", os.defpath)
        environment["PATH"] = str(self.path) + os.pathsep + current_path
        return environment


def run_script(script, *args, env=None, fake_bin=None, input_text=None):
    """Run a real script with controlled arguments, environment, stdin, and PATH."""
    environment = os.environ.copy()
    if env is not None:
        environment.update(env)
    if fake_bin is not None:
        fake_bin.prepend_to_path(environment)

    stdin_options = {"stdin": subprocess.DEVNULL}
    if input_text is not None:
        stdin_options = {"input": input_text}

    return subprocess.run(
        [str(script), *args],
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        **stdin_options,
    )
