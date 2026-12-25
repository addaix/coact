"""What a published server needs of the code its tools live in.

A scaffold names its tools as ``'module:function'`` refs, which the machine that runs it
must be able to import. :func:`plan_code` says, for each top-level module of the refs, how
it gets there:

- part of the standard library: nothing to do;
- an installed release: a line for ``requirements.txt``;
- code of your own (an editable install, a folder on the path, a single file): a copy
  under :data:`CODE_DIR`. All modules its distribution lists go along (of one that lists
  none, the packages and ``.py`` modules beside the code are named in a warning, except
  tests, docs, scripts and the like), and so do the dependencies it declares: as
  requirements, or as copies when they are editable too;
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
from contextlib import suppress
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
_SKIPPED = {"__pycache__", "node_modules"}
#: Packages and modules beside another that are no part of what a project ships.
_NOT_SHIPPED = {"test", "tests", "docs", "examples", "scripts", "misc"} | {
    "setup",
    "conftest",
}
_COMPILED = (".so", ".pyd", ".dylib")


@dataclass
class CodePlan:
    """How the code behind some refs reaches the server: see :func:`plan_code`."""

    requirements: list[str] = field(default_factory=list)
    #: The files to copy, by their path under :data:`CODE_DIR`.
    copies: dict[str, Path] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    #: The copies that are not Python source, to look at before they are deployed.
    look_at: list[str] = field(default_factory=list)

    def modules(self) -> dict[str, int]:
        """What is copied: each top-level name with its number of files."""
        tops = [rel.split("/")[0] for rel in self.copies]
        return {top: tops.count(top) for top in dict.fromkeys(tops)}


def plan_code(refs: Iterable[str]) -> CodePlan:
    """The requirements and the copies that make ``refs`` importable elsewhere.

    >>> plan_code(['os.path:basename'])
    CodePlan(requirements=[], copies={}, warnings=[], look_at=[])
    >>> plan_code(['no_such_module_here:f']).warnings[0]
    "'no_such_module_here' was not found: add what provides it to requirements.txt"
    """
    plan = CodePlan()
    todo = list(dict.fromkeys(ref.split(":")[0].split(".")[0] for ref in refs))
    asked = set(todo)
    done: set[str] = set()
    while todo:
        module = todo.pop(0)
        if module in done or module in sys.stdlib_module_names:
            continue
        done.add(module)
        path = _module_path(module, None if module in RESERVED else plan)
        if module in RESERVED:
            if module in asked or path is not None:
                raise ValueError(
                    f"a module named {module!r} cannot go into a scaffold, which has a "
                    "folder of that name; rename it"
                )
            plan.warnings.append(
                f"{module!r} is listed by a project of yours, and there is no "
                f"{module}.py or {module}/__init__.py to copy. Should your tools import "
                "it, rename it: a scaffold has a folder of that name"
            )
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
        if beside := _unlisted_beside(path, dist):
            plan.warnings.append(
                f"beside {module!r} are {', '.join(beside)}: if your tools import them, "
                f"copy them to {CODE_DIR}/"
            )
        for line in _dependencies(dist):
            todo.extend(_plan_dependency(line, plan))
    plan.requirements = list(dict.fromkeys(plan.requirements))
    return plan


def check_free(plan: CodePlan, dest: Path) -> None:
    """Raise when a copy has the name of something that no publish put there."""
    folder = dest / CODE_DIR
    ours = _names_in(folder / WRITTEN)
    for name in plan.modules():
        if name not in ours and os.path.lexists(folder / name):
            raise FileExistsError(
                f"{folder / name} is not known as written by a publish and has the name "
                "of a copy to make: move it away first"
            )


def copy_code(plan: CodePlan, dest: Path) -> None:
    """Make the copies of ``plan`` in ``dest / CODE_DIR``.

    They replace what an earlier publish wrote there, also when the plan has none. What
    somebody else put there stays; see :func:`check_free`. After a failure
    all is as it was, or the error names the folder that holds the earlier copies.
    """
    check_free(plan, dest)
    folder = dest / CODE_DIR
    written = folder / WRITTEN
    if not plan.copies and not written.is_file():
        return
    tag = uuid.uuid4().hex[:8]
    fresh, old = dest / f".{CODE_DIR}-new-{tag}", dest / f".{CODE_DIR}-old-{tag}"
    earlier, names = _names_in(written), list(plan.modules())
    moved: list[tuple[Path, Path]] = []

    def move(source: Path, target: Path) -> None:
        # noted first: an interrupt may come right after the move
        moved.append((source, target))
        os.replace(source, target)

    def put_back() -> None:
        for source, target in reversed(moved):
            if os.path.lexists(target) and not os.path.lexists(source):
                os.replace(target, source)
        if old.exists() and os.listdir(old):
            raise OSError("something else has the name of an earlier copy")

    def stands(name: str) -> bool:
        """Whether what has this name now was put there by a publish, this or an earlier."""
        put = name in names and not os.path.lexists(fresh / name)
        left = name in earlier and not os.path.lexists(old / name)
        return (put or left) and os.path.lexists(folder / name)

    try:
        for rel, source in plan.copies.items():
            target = fresh / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        fresh.mkdir(parents=True, exist_ok=True)
        (fresh / WRITTEN).write_text(json.dumps(names), encoding="utf-8")
        old.mkdir()
        folder.mkdir(exist_ok=True)
        for name in (*earlier, WRITTEN):
            if os.path.lexists(folder / name):
                move(folder / name, old / name)
        for name in (*names, WRITTEN):
            if os.path.lexists(folder / name):  # (a move would replace a file)
                raise FileExistsError(f"{folder / name} was put there just now")
            move(fresh / name, folder / name)
    except BaseException as error:
        try:
            put_back()
        except BaseException as failure:  # a second interrupt too
            there = [n for n in dict.fromkeys([*earlier, *names]) if stands(n)]
            with suppress(OSError):  # so that the next publish may replace them
                written.write_text(json.dumps(there), encoding="utf-8")
            kind = OSError if isinstance(failure, Exception) else type(failure)
            raise kind(
                f"the earlier copies could not be put back ({failure}): see {old}. "
                f"Publishing again makes new ones, once nothing else in {folder} has "
                "the name of one"
            ) from error
        with suppress(OSError):
            old.rmdir()
        raise
    else:
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)


def _names_in(written: Path) -> list[str]:
    """The names an earlier publish noted, bare names only."""
    try:
        names = json.loads(written.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [n for n in names if isinstance(n, str) and re.fullmatch(r"\w[^/\\:]*", n)]


def _module_path(module: str, plan: Optional[CodePlan] = None) -> Optional[Path]:
    """The folder of a package or the file of a module; when there is none, None and a
    warning in ``plan``."""
    try:
        spec = find_spec(module)
    except (ImportError, ValueError):
        spec = None
    if spec is not None and spec.origin and Path(spec.origin).is_file():
        origin = Path(spec.origin)
        return origin.parent if spec.submodule_search_locations else origin
    if plan is not None and spec is not None and spec.submodule_search_locations:
        plan.warnings.append(
            f"{module!r} is a folder without an __init__.py, which is not looked into: "
            f"add what provides it to requirements.txt, or copy it to {CODE_DIR}/"
        )
    elif plan is not None:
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
    """The distribution that ``path``, a package folder or a module file, belongs to:
    the one that wrote it, else the innermost project that holds it. (A project may hold
    others, and a virtual environment with releases.)"""
    file = path / "__init__.py" if path.is_dir() else path
    real = file.resolve()
    holders: list[tuple[int, metadata.Distribution]] = []
    for dist in metadata.distributions():
        if not dist.metadata["Name"]:
            continue  # broken metadata
        project = _project_folder(dist)
        if project is None:
            if _lists(dist, file):
                return dist
        elif project in real.parents:
            holders.append((len(project.parts), dist))
    return max(holders, key=lambda found: found[0])[1] if holders else None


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


def _require(
    dist: metadata.Distribution, plan: CodePlan, *, extras: str = "", marker: str = ""
) -> None:
    """Add the line that installs the same ``dist`` elsewhere."""
    name, source = dist.metadata["Name"] + extras, _direct_url(dist)
    url, folder = source.get("url", ""), source.get("subdirectory")
    end = f"#subdirectory={folder}" if folder else ""
    if vcs := source.get("vcs_info"):
        line = f"{name} @ {vcs['vcs']}+{url}@{vcs['commit_id']}{end}"
    elif url.startswith("http"):
        line = f"{name} @ {url}{end}"
    else:
        line = f"{name}=={dist.version}"
        if url:
            plan.warnings.append(
                f"{line!r} was installed here from a local file: check that the index "
                "has the same package under that name"
            )
    plan.requirements.append(f"{line} ; {marker}" if marker else line)


def _plan_dependency(requirement: str, plan: CodePlan) -> list[str]:
    """Plan what local code declares it needs; returns the modules to copy for it, when it
    is an editable install itself."""
    line, _, marker = (part.strip() for part in requirement.partition(";"))
    name, extras = re.match(r"([\w.-]*)\s*(\[[^\]]*\])?", line).groups()
    try:
        dist = metadata.distribution(name)
    except (metadata.PackageNotFoundError, ValueError):
        dist = None
    if dist is None or not dist.metadata["Name"] or not _is_editable(dist):
        if dist is not None and dist.metadata["Name"] and _direct_url(dist):
            _require(dist, plan, extras=extras or "", marker=marker)
        else:
            plan.requirements.append(requirement)
        return []
    modules = _modules_of(dist)
    if not any(_module_path(module) for module in modules):
        plan.requirements.append(requirement)
        plan.warnings.append(
            f"{line!r} is a project of your own whose code was not found: copy it to "
            f"{CODE_DIR}/ and take it out of requirements.txt, unless the index has it"
        )
        return []
    if extras:
        plan.warnings.append(
            f"{line!r} is copied without what {extras} asks for: add that to "
            "requirements.txt"
        )
    return modules


def _modules_of(dist: metadata.Distribution) -> list[str]:
    """The top-level modules of an editable ``dist``: those it lists, else the one of its
    name, if there is one."""
    if listed := (dist.read_text("top_level.txt") or "").split():
        return listed
    guess = re.sub(r"[-.]+", "_", dist.metadata["Name"])
    return [guess] if _module_path(guess) else []


def _unlisted_beside(path: Path, dist: metadata.Distribution) -> list[str]:
    """The packages and modules next to ``path``, when ``dist`` does not list its own."""
    if dist.read_text("top_level.txt"):
        return []
    packages = [file.parent for file in path.parent.glob("*/__init__.py")]
    beside = [p for p in (*packages, *path.parent.glob("*.py")) if p != path]
    return sorted(p.name for p in beside if p.stem not in _NOT_SHIPPED)


def _dependencies(dist: metadata.Distribution) -> list[str]:
    """The declared dependencies of ``dist``, those of its extras left out."""
    lines = dist.requires or []
    return [x for x in lines if not re.search(r"\bextra\b", x.partition(";")[2])]


# -- files ------------------------------------------------------------------------


def _add_files(module: str, path: Path, plan: CodePlan) -> None:
    """Plan the copies of ``module``, and say what deserves a look."""
    links: list[str] = []
    if path.is_symlink():
        plan.warnings.append(
            f"{module!r} is a link itself: what it leads to is copied, "
            f"{path.resolve().name!r}"
        )
    if path.is_dir():
        found = {f"{module}/{rel}": path / rel for rel in _files(path, links)}
    else:
        found = {path.name: path}
    plan.copies.update(found)
    compiled = [rel for rel in found if rel.endswith(_COMPILED)]
    others = [
        rel
        for rel in found
        if not rel.endswith((".py", ".pyi", "/py.typed", *_COMPILED))
    ]
    plan.look_at.extend(compiled + others)
    for files, what in (
        (
            compiled,
            "compiled for this machine, which may not load where the server runs",
        ),
        (others, "not Python code: look whether they may be deployed"),
        (links, "links, which are left out"),
    ):
        if files:
            some = ", ".join(files[:5]) + (", ..." if len(files) > 5 else "")
            plan.warnings.append(f"{module!r} has files that are {what}: {some}")


def _files(root: Path, links: list[str]) -> Iterator[str]:
    """The files of a package to copy, as paths relative to it.

    Left out: hidden ones, caches, virtual environments, earlier scaffolds, and links,
    which may lead anywhere and are added to ``links``.
    """
    for folder, dirs, names in os.walk(root):
        here = Path(folder)

        def rel(name: str) -> str:
            return (here / name).relative_to(root).as_posix()

        shown = [n for n in sorted(dirs) if not n.startswith(".") and n not in _SKIPPED]
        links.extend(rel(n) for n in shown if (here / n).is_symlink())
        dirs[:] = [
            n
            for n in shown
            if not (here / n).is_symlink() and not _is_foreign(here / n)
        ]
        for name in sorted(names):
            if name.startswith(".") or name.endswith((".pyc", ".pyo")):
                continue
            if (here / name).is_symlink():
                links.append(rel(name))
            else:
                yield rel(name)


def _is_foreign(folder: Path) -> bool:
    """A virtual environment, or a scaffold that a publish left inside the package."""
    return (folder / "pyvenv.cfg").is_file() or (
        folder / "server/connector_config.json"
    ).is_file()
