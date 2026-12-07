import tomllib
from fnmatch import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_installed_package_includes_the_mocks():
    # FR9: an external harness (Heptapod Gym) imports create_app from an installed Heptapod,
    # so the wheel must carry mocks/ and not only core/, adapters/ and agent/.
    # Matches packages the way setuptools' find_packages does: dotted names against `include`.
    include = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["packages"]["find"]["include"]
    for name in ("mocks", "mocks.crm_service", "mocks.ticketing_service", "mocks.inventory_service"):
        assert (ROOT / name.replace(".", "/") / "__init__.py").exists()
        assert any(fnmatch(name, pattern) for pattern in include), f"{name} is left out of the package"
