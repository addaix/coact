"""What a published server needs of the code its tools live in.

A scaffold names its tools as ``'module:function'`` refs, which the machine that runs it
must be able to import. :func:`plan_code` says, for each top-level module of the refs, how
it gets there:

- part of the standard library: nothing to do;
- an installed release (it lies in ``site-packages`` and came from an index): a pinned
  line for ``requirements.txt``;
- anything else (an editable install, a folder on the path, a single file): a copy under
  :data:`CODE_DIR`, with the declared dependencies of its distribution as requirements;
- not found: a warning.

:func:`copy_code` makes the copies. Nothing is imported on the way.
"""

from __future__ import annotations

import re
import shutil
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path
from typing import Optional

#: The folder of a scaffold that holds the copies.
CODE_DIR = "packages"
#: Not copied, beside everything hidden (``.git``, ``.env``, ...).
_LEFT_OUT = {"__pycache__", "node_modules"}
_INSTALLED = {"site-packages", "dist-packages"}


@dataclass
class CodePlan:
    """How the code behind some refs reaches the server: see :func:`plan_code`."""

    requirements: list[str] = field(default_factory=list)
    copies: dict[str, Path] = field(
        default_factory=dict
    )  # module -> its folder or file
    warnings: list[str] = field(default_factory=list)


def plan_code(refs: Iterable[str]) -> CodePlan:
    """The requirements and the copies that make ``refs`` importable elsewhere.

    >>> plan_code(['os.path:basename'])
    CodePlan(requirements=[], copies={}, warnings=[])
    >>> plan_code(['no_such_module_here:f']).warnings[0]
    "'no_such_module_here' was not found: add what provides it to requirements.txt"
    """
    plan = CodePlan()
    modules = dict.fromkeys(ref.split(":")[0].split(".")[0] for ref in refs)
    for module in modules:
        if module in sys.stdlib_module_names:
            continue
        path = _module_path(module)
        if path is None:
            plan.warnings.append(
                f"{module!r} was not found: add what provides it to requirements.txt"
            )
            continue
        dist = _distribution_of(module)
        if dist is not None and _is_release(dist, path):
            plan.requirements.append(f"{dist.metadata['Name']}=={dist.version}")
            continue
        plan.copies[module] = path
        if dist is None:
            plan.warnings.append(
                f"{module!r} declares no dependencies: add what it imports to "
                "requirements.txt"
            )
        else:
            plan.requirements.extend(_dependencies(dist))
            plan.warnings.extend(
                f"{line!r} is installed here from a local source: check that the index "
                "has the same package under that name, else copy it by hand"
                for line in _dependencies(dist)
                if _is_local(line)
            )
    plan.requirements = list(dict.fromkeys(plan.requirements))
    plan.warnings = list(dict.fromkeys(plan.warnings))
    return plan


def copy_code(plan: CodePlan, dest: Path) -> None:
    """Copy the planned code into ``dest / CODE_DIR``."""
    dest = dest.resolve()

    def left_out(folder: str, names: list[str]) -> set[str]:
        here = Path(folder)
        return {
            name
            for name in names
            if name.startswith(".")
            or name in _LEFT_OUT
            or name.endswith((".pyc", ".pyo"))
            or (here / name).resolve()
            in (dest, *here.resolve().parents, here.resolve())
        }

    for source in plan.copies.values():
        target = dest / CODE_DIR / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(
                source,
                target,
                ignore=left_out,
                ignore_dangling_symlinks=True,
                dirs_exist_ok=True,
            )
        else:
            shutil.copy(source, target)


def _module_path(module: str) -> Optional[Path]:
    """The folder of a package or the file of a module; None when it is not to be found
    (a namespace package, spread over several folders, counts as that)."""
    try:
        spec = find_spec(module)
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.origin or not Path(spec.origin).is_file():
        return None
    origin = Path(spec.origin)
    return origin.parent if spec.submodule_search_locations else origin


def _distribution_of(module: str) -> Optional[metadata.Distribution]:
    """The installed distribution that provides ``module``. An editable install may not
    list its modules, so one of the same name counts too."""
    for name in (*metadata.packages_distributions().get(module, ()), module):
        try:
            return metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
    return None


def _is_release(dist: metadata.Distribution, path: Path) -> bool:
    """Whether ``path`` is what installing ``dist`` from an index put there."""
    return bool(_INSTALLED & set(path.parts)) and not dist.read_text("direct_url.json")


def _dependencies(dist: metadata.Distribution) -> list[str]:
    """The declared dependencies of ``dist``, those of its extras left out."""
    return [
        line for line in dist.requires or [] if "extra" not in line.partition(";")[2]
    ]


def _is_local(requirement: str) -> bool:
    """Whether what meets ``requirement`` here did not come from an index."""
    name = re.match(r"[\w.-]+", requirement)
    try:
        dist = metadata.distribution(name.group()) if name else None
    except metadata.PackageNotFoundError:
        return False
    return dist is not None and bool(dist.read_text("direct_url.json"))
