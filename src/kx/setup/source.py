"""Give each clone, task worktree and executor the same relative uv dependency on kx."""

from __future__ import annotations

import tomllib
from pathlib import Path

from kx.ledger.config import KxError

LOCAL = ".kx/kx"


def files() -> tuple[Path, Path]:
    """The package and its build file, from either an editable checkout or a wheel."""
    package = Path(__file__).resolve().parents[1]
    build = package.parents[1] / "pyproject.toml"
    if package.parent.name != "src" or not build.is_file():
        build = package / "setup" / "_source.toml"
    if not build.is_file():
        raise KxError("cannot locate the kx build file", fix="reinstall kx from a wheel or an editable checkout")
    return package, build


def link(root: Path):
    """Only projects that opt in via pyproject.toml get local links. Never rewrite a project or a lockfile."""
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return
    try:
        with pyproject.open("rb") as f:
            src = tomllib.load(f)["tool"]["uv"]["sources"]["kx"]
    except (tomllib.TOMLDecodeError, KeyError, TypeError):
        return
    if not isinstance(src, dict) or src.get("path") != LOCAL:
        return
    package, build = files()
    base = root / LOCAL
    try:
        if base.is_symlink() or (base / "src").is_symlink():
            raise KxError(f"refusing to write through a symlink under {base}")
        (base / "src").mkdir(parents=True, exist_ok=True)
        for link, target in ((base / "src/kx", package), (base / "pyproject.toml", build)):
            if link.is_symlink():
                if link.resolve() == target:
                    continue
                link.unlink()
            if link.exists():
                raise KxError(f"cannot create a local kx link over {link}", fix="move the existing file aside")
            link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as e:
        raise KxError(f"cannot link the local kx installation in {base}: {e}") from None
