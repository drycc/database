"""Render and lint the database chart with its real Helm dependencies."""

from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_CHART = PROJECT_ROOT / "charts" / "database"
_active_chart = None


def _run_helm(arguments, *, capture_output=False):
    result = subprocess.run(
        ["helm", *arguments],
        text=True,
        capture_output=capture_output,
        check=False,
    )
    if result.returncode:
        output = ""
        if capture_output:
            output = f"\n{result.stdout}{result.stderr}"
        raise RuntimeError(
            f"helm {' '.join(arguments)} failed with status {result.returncode}{output}"
        )
    return result


@contextmanager
def prepared_chart():
    """Prepare one temporary chart copy for a test class and clean it up."""
    global _active_chart
    if _active_chart is not None:
        raise RuntimeError("a temporary database chart is already prepared")

    with tempfile.TemporaryDirectory(prefix="database-chart-") as directory:
        chart = Path(directory) / "database"
        shutil.copytree(SOURCE_CHART, chart)
        _run_helm(["dependency", "build", str(chart)])
        _active_chart = chart
        try:
            yield chart
        finally:
            _active_chart = None


def render_chart(
    values: dict[str, str], *, extra_templates: dict[str, str] | None = None
) -> str:
    """Render the prepared chart with optional temporary helper-probe templates."""
    if _active_chart is None:
        raise RuntimeError("render_chart() requires an active prepared_chart() context")

    probe_paths = []
    for name, source in (extra_templates or {}).items():
        path = _active_chart / "templates" / name
        if path.exists():
            raise ValueError(f"helper probe would overwrite chart template {name}")
        path.write_text(source, encoding="utf-8")
        probe_paths.append(path)

    try:
        arguments = [
            "template",
            "drycc-database",
            str(_active_chart),
            "--namespace",
            "drycc",
        ]
        for name, value in values.items():
            arguments.extend(["--set", f"{name}={value}"])
        return _run_helm(arguments, capture_output=True).stdout
    finally:
        for path in probe_paths:
            path.unlink()


def lint_chart() -> None:
    """Lint a freshly prepared copy of the database chart."""
    with prepared_chart() as chart:
        _run_helm(["lint", str(chart)])


def main():
    if sys.argv[1:] != ["lint"]:
        raise SystemExit(f"usage: {Path(__file__).name} lint")
    lint_chart()


if __name__ == "__main__":
    main()
