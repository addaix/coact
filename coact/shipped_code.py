"""What a published server needs of the code its tools live in.

A scaffold names its tools as ``'module:function'`` refs, which the machine that runs it
must be able to import. :func:`plan_code` says, for each top-level module of the refs, how
it gets there:

- part of the standard library: nothing to do;
- an installed release: a line for ``requirements.txt``;
- code of your own (an editable install, a folder on the path, a single file): a copy
  under :data:`CODE_DIR`. All modules of its distribution go along, and so do the
  dependencies it declares: as requirements, or as copies when they are editable too;
- not found: a warning.

The plan lists every file, so a dry run says what a real one does; :func:`copy_code` makes
the copies. Nothing is imported on the way.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse
from urllib.request import url2pathname

#: The folder of a scaffold that holds the copies.
CODE_DIR = "packages"
#: Beside the copies: the names a publish wrote, which the next one replaces.
WRITTEN = ".written-by-coact.json"
#: Top-level names that the scaffold itself uses.
RESERVED = {"server"}
_SKIPPED_DIRS = {"__pycache__", "node_modules"}
_COMPILED = (".so", ".pyd", ".dylib")


@dataclass
class CodePlan:
    """How the code behind some refs reaches the server: see :func:`plan_code`."""

    requirements: list[str] = field(default_factory=list)
    #: The files to copy, by their path under :data:`CODE_DIR`.
    copies: dict[str, Path] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def modules(self) -> dict[str, int]:
        """What is copied: each top-level name with its number of files."""
        tops = [rel.split("/")[0] for rel in self.copies]
        return {top: tops.count(top) for top in dict.fromkeys(tops)}


def plan_code(refs: Iterable[str]) -> CodePlan:
    """The requirements and the copies that make ``refs`` importable elsewhere.

    >>> plan_code(['os.path:basename'])
    CodePlan(requirements=[], copies={}, warnings=[])
    >>> plan_code(['no_such_module_here:f']).warnings[0]
    "'no_such_module_here' was not found: add what provides it to requirements.txt"
    """
    plan = CodePlan()
    todo = list(dict.fromkeys(ref.split(":")[0].split(".")[0] for ref in refs))
    if taken := RESERVED & set(todo):
        raise ValueError(
            f"a module named {taken.pop()!r} cannot hold the tools of a scaffold, which "
            "has a folder of that name; rename it"
        )
    done: set[str] = set()
    while todo:
        module = todo.pop(0)
        if module in done or module in sys.stdlib_module_names:
            continue
        done.add(module)
        path = _module_path(module, plan)
        if path is None:
            continue
        dist = _owner(path)
        if dist is not None and not _is_editable(dist):
            _require(dist, plan)
            continue
        _add_files(module, path, plan)
        if dist is None:
            plan.warnings.append(
                f"{module!r} declares no dependencies: add the packages it imports to "
                f"requirements.txt, and modules of your own to {CODE_DIR}/"
            )
            continue
        todo.extend(_modules_of(dist))
        for line in _dependencies(dist):
            local = _editable_modules(line)
            todo.extend(local)
            if not local:
                plan.requirements.append(line)
    plan.requirements = list(dict.fromkeys(plan.requirements))
    return plan


def copy_code(plan: CodePlan, dest: Path) -> None:
    """Make the copies of ``plan`` in ``dest / CODE_DIR``.

    They replace what an earlier publish wrote there, also when the plan has none; what
    somebody else put there stays, unless it has the name of a copy.
    """
    folder = dest / CODE_DIR
    written = folder / WRITTEN
    if not plan.copies and not written.is_file():
        return
    fresh = dest / f".{CODE_DIR}-{uuid.uuid4().hex[:8]}"
    try:
        for rel, source in plan.copies.items():
            target = fresh / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        folder.mkdir(parents=True, exist_ok=True)
        names = list(plan.modules())
        for name in {*names, *_names_in(written)}:
            _remove(folder / name)
        written.write_text(json.dumps(names), encoding="utf-8")
        for name in names:
            os.replace(fresh / name, folder / name)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)


def _names_in(written: Path) -> list[str]:
    """The names an earlier publish noted, bare names only."""
    try:
        names = json.loads(written.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [n for n in names if isinstance(n, str) and re.fullmatch(r"\w+(\.py)?", n)]


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _module_path(module: str, plan: CodePlan) -> Optional[Path]:
    """The folder of a package or the file of a module; a warning when there is none."""
    try:
        spec = find_spec(module)
    except (ImportError, ValueError):
        spec = None
    if spec is not None and spec.origin and Path(spec.origin).is_file():
        origin = Path(spec.origin)
        return origin.parent if spec.submodule_search_locations else origin
    if spec is not None and spec.submodule_search_locations:
        plan.warnings.append(
            f"{module!r} is a folder without an __init__.py, which is not looked into: "
            f"add what provides it to requirements.txt, or copy it to {CODE_DIR}/"
        )
    else:
        plan.warnings.append(
            f"{module!r} was not found: add what provides it to requirements.txt"
        )
    return None


# -- distributions ----------------------------------------------------------------


def _direct_url(dist: metadata.Distribution) -> dict:
    """Where ``dist`` was installed from, when that was not an index (PEP 610)."""
    try:
        found = json.loads(dist.read_text("direct_url.json") or "{}")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _project_folder(dist: metadata.Distribution) -> Optional[Path]:
    """The project that an editable ``dist`` runs from; None for any other."""
    source = _direct_url(dist)
    if (source.get("dir_info") or {}).get("editable"):
        return Path(url2pathname(urlparse(source.get("url", "")).path)).resolve()
    where = Path(str(dist.locate_file(""))).resolve()
    if {"site-packages", "dist-packages"} & set(where.parts):
        return None
    # ``setup.py develop`` leaves its metadata in the project itself
    return where if any(where.glob("*.egg-info")) else None


def _is_editable(dist: metadata.Distribution) -> bool:
    return _project_folder(dist) is not None


def _owner(path: Path) -> Optional[metadata.Distribution]:
    """The distribution that ``path``, a package folder or a module file, belongs to."""
    file = path / "__init__.py" if path.is_dir() else path
    for dist in metadata.distributions():
        project = _project_folder(dist)
        if project is not None:
            owns = project in file.resolve().parents
        else:
            owns = _lists(dist, file)
        if owns and dist.metadata["Name"]:  # (none: broken metadata)
            return dist
    return None


def _lists(dist: metadata.Distribution, file: Path) -> bool:
    """Whether ``file`` is one that installing ``dist`` wrote."""
    try:
        rel = file.relative_to(str(dist.locate_file(""))).as_posix()
    except ValueError:
        return False
    record = dist.read_text("RECORD")
    if record is None:  # an older kind of install
        return rel in {entry.as_posix() for entry in dist.files or ()}
    return re.search(rf'^"?{re.escape(rel)}"?,', record, re.MULTILINE) is not None


def _require(dist: metadata.Distribution, plan: CodePlan) -> None:
    """Add the line that installs the same ``dist`` elsewhere."""
    name, source = dist.metadata["Name"], _direct_url(dist)
    url = source.get("url", "")
    if vcs := source.get("vcs_info"):
        plan.requirements.append(f"{name} @ {vcs['vcs']}+{url}@{vcs['commit_id']}")
    elif url.startswith("http"):
        plan.requirements.append(f"{name} @ {url}")
    else:
        plan.requirements.append(f"{name}=={dist.version}")
        if url:
            plan.warnings.append(
                f"'{name}=={dist.version}' was installed here from a local file: check "
                "that the index has the same package under that name"
            )


def _modules_of(dist: metadata.Distribution) -> list[str]:
    """The top-level modules of an editable ``dist``: those it lists, else its name."""
    listed = (dist.read_text("top_level.txt") or "").split()
    return listed or [re.sub(r"[-.]+", "_", dist.metadata["Name"])]


def _dependencies(dist: metadata.Distribution) -> list[str]:
    """The declared dependencies of ``dist``, those of its extras left out."""
    lines = dist.requires or []
    return [x for x in lines if not re.search(r"\bextra\b", x.partition(";")[2])]


def _editable_modules(requirement: str) -> list[str]:
    """The modules of what meets ``requirement`` here, when that is an editable install
    whose code can be found."""
    name = re.match(r"[\w.-]+", requirement)
    try:
        dist = metadata.distribution(name.group()) if name else None
    except metadata.PackageNotFoundError:
        return []
    if dist is None or not dist.metadata["Name"] or not _is_editable(dist):
        return []
    modules = _modules_of(dist)
    return modules if all(_module_path(m, CodePlan()) for m in modules) else []


# -- files ------------------------------------------------------------------------


def _add_files(module: str, path: Path, plan: CodePlan) -> None:
    """Plan the copies of ``module``, and say what deserves a look."""
    if not path.is_dir():
        plan.copies[path.name] = path
        found, links = [path.name], []
    else:
        links = []
        found = []
        for rel in _files(path, links):
            plan.copies[f"{module}/{rel}"] = path / rel
            found.append(rel)
    compiled = [rel for rel in found if rel.endswith(_COMPILED)]
    others = [
        rel
        for rel in found
        if not rel.endswith((".py", ".pyi", *_COMPILED))
        and not rel.endswith("py.typed")
    ]
    for files, what in (
        (
            compiled,
            "compiled for this machine, which may not load where the server runs",
        ),
        (others, "not Python code: look whether they may be deployed"),
        (links, "links that lead elsewhere, left out"),
    ):
        if files:
            some = ", ".join(files[:5]) + (", ..." if len(files) > 5 else "")
            plan.warnings.append(f"{module!r} has {len(files)} files {what} ({some})")


def _files(root: Path, links: list[str]) -> Iterator[str]:
    """The files of a package to copy, as paths relative to it.

    Left out: hidden ones, caches, virtual environments and earlier scaffolds. A linked
    file counts when it leads to a file of the package that is itself not left out by its
    name; every other link is added to ``links``.
    """
    real_root = root.resolve()
    for folder, dirs, names in os.walk(root):
        here = Path(folder)
        rel = here.relative_to(root)
        keep = []
        for name in sorted(dirs):
            if name.startswith(".") or name in _SKIPPED_DIRS:
                continue
            if (here / name).is_symlink():
                links.append((rel / name).as_posix())
            elif not _is_foreign(here / name):
                keep.append(name)
        dirs[:] = keep
        for name in sorted(names):
            if name.startswith(".") or name.endswith((".pyc", ".pyo")):
                continue
            if (here / name).is_symlink():
                real = (here / name).resolve()
                inside = real_root in real.parents and real.is_file()
                if not inside or any(
                    part.startswith(".") for part in real.relative_to(real_root).parts
                ):
                    links.append((rel / name).as_posix())
                    continue
            yield (rel / name).as_posix()


def _is_foreign(folder: Path) -> bool:
    """A virtual environment, or a scaffold that a publish left inside the package."""
    return (folder / "pyvenv.cfg").is_file() or (
        folder / "server/connector_config.json"
    ).is_file()
