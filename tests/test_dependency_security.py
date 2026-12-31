"""DEN-83 dependency remediation & supply-chain pin invariants."""

from __future__ import annotations

from pathlib import Path
import re
import tomllib

REPO_ROOT = Path(__file__).resolve().parents[1]


def _parse_version(raw: str) -> tuple[int, ...]:
    parts = [int(token) for token in re.findall(r"\d+", raw.split("+")[0])]
    return tuple(parts)


def test_uv_lock_resolves_remediated_critical_and_high_versions() -> None:
    lock_data = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    packages = {
        str(pkg["name"]).lower(): str(pkg["version"])
        for pkg in lock_data.get("package", [])
        if isinstance(pkg, dict) and "name" in pkg and "version" in pkg
    }
    minimums = {
        "pillow": (13, 0, 0),
        "python-multipart": (0, 0, 31),
        "starlette": (1, 3, 1),
        "pytest": (9, 0, 3),
    }
    for name, minimum in minimums.items():
        assert name in packages, f"{name} missing from uv.lock"
        resolved = _parse_version(packages[name])
        assert resolved >= minimum, f"{name}=={packages[name]} is below remediated {minimum}"


def test_pyproject_uses_exact_pins_and_no_floating_tags() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = list(pyproject["project"]["dependencies"])
    deps.extend(pyproject["project"]["optional-dependencies"]["dev"])
    for spec in deps:
        assert "==" in str(spec), f"Dependency must use exact == pin: {spec}"

    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert ":latest" not in dockerfile
    assert "@sha256:" in dockerfile
