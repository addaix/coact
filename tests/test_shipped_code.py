"""The scaffold of a remote connector carries the code of its tools."""

import json
import os
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import pytest

from coact import IntegrationSpec, integration_spec_from, publish_mcpb, publish_remote
from coact.shipped_code import CodePlan, copy_code, plan_code


@pytest.fixture
def mypkg(tmp_path, monkeypatch):
    """A local package that is on the path and not installed."""
    root = tmp_path / "src"
    package = root / "demo_tools_pkg"
    (package / "sub").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "sub/__init__.py").write_text("")
    (package / "sub/tools.py").write_text("def shout(text):\n    return text.upper()\n")
    (package / ".env").write_text("KEY=1")
    (package / "__pycache__").mkdir()
    (package / "__pycache__/x.pyc").write_text("")
    monkeypatch.syspath_prepend(str(root))
    return package


def scaffold(ref, dest, **kwargs):
    return publish_remote([ref], name="demo", dest=str(dest), **kwargs)


def install(site, name, *, modules=(), requires=(), version="1.2", **direct_url):
    """An installed distribution, as an installer leaves it in ``site``."""
    info = site / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    lines += [f"Requires-Dist: {line}" for line in requires]
    (info / "METADATA").write_text("\n".join(lines) + "\n")
    files = [f"{info.name}/METADATA,,"]
    for module in modules:
        if direct_url.get("dir_info"):
            continue
        (site / module).mkdir()
        (site / module / "__init__.py").write_text("def f(): ...\n")
        files.append(f"{module}/__init__.py,,")
    (info / "RECORD").write_text("\n".join(files) + "\n")
    if direct_url:
        (info / "direct_url.json").write_text(json.dumps(direct_url))
    if direct_url.get("dir_info"):
        (info / "top_level.txt").write_text("\n".join(modules))


def editable(folder):
    return {"url": folder.as_uri(), "dir_info": {"editable": True}}


@pytest.fixture
def site(tmp_path, monkeypatch):
    folder = tmp_path / "lib/site-packages"
    folder.mkdir(parents=True)
    monkeypatch.syspath_prepend(str(folder))
    return folder


def run_elsewhere(artifact, tmp_path, call="app('hi')"):
    """The generated app, with a stand-in for py2mcp, on a machine without the source."""
    stub = tmp_path / "stub/py2mcp"
    stub.mkdir(parents=True, exist_ok=True)
    (stub / "__init__.py").write_text("")
    (stub / "http.py").write_text(
        "import importlib\n"
        "def mk_http_app(refs, **kw):\n"
        "    module, name = refs[0].split(':')\n"
        "    return getattr(importlib.import_module(module), name)\n"
    )
    done = subprocess.run(
        [sys.executable, "-S", "-c", f"from server.app import app; print({call})"],
        cwd=artifact,
        env={**os.environ, "PYTHONPATH": str(stub.parent)},
        capture_output=True,
        text=True,
    )
    return done.stdout.strip() or done.stderr


def test_local_code_is_copied_and_runs_elsewhere(mypkg, tmp_path):
    res = scaffold("demo_tools_pkg.sub.tools:shout", tmp_path / "out")
    copied = res.artifact / "packages/demo_tools_pkg"
    assert (copied / "sub/tools.py").is_file()
    assert not (copied / ".env").exists() and not (copied / "__pycache__").exists()
    assert "package[s] ./packages/" in (res.artifact / "Dockerfile").read_text()
    assert "`demo_tools_pkg`" in (res.artifact / "DEPLOY.md").read_text()
    assert any("declares no dependencies" in w for w in res.warnings)
    assert run_elsewhere(res.artifact, tmp_path) == "HI"


def test_a_dry_run_names_the_copy_and_makes_none(mypkg, tmp_path):
    res = scaffold("demo_tools_pkg.sub.tools:shout", tmp_path / "out", dry_run=True)
    assert "packages/demo_tools_pkg" in res.files
    assert not (tmp_path / "out").exists()


def test_the_standard_library_needs_nothing(tmp_path):
    res = scaffold("os.path:basename", tmp_path)
    assert not (res.artifact / "packages").exists()
    assert "tools need\n```\n\n## 2." in (res.artifact / "DEPLOY.md").read_text()


def test_an_installed_release_is_a_requirement(site):
    install(site, "other-name", modules=["demo_tools_pkg"], requires=["other>=1"])
    plan = plan_code(["demo_tools_pkg:f"])
    assert plan.requirements == ["other-name==1.2"]
    assert not plan.copies and not plan.warnings


@pytest.mark.parametrize(
    "source, line, warned",
    [
        (
            {
                "url": "https://example.com/x.git",
                "vcs_info": {"vcs": "git", "commit_id": "abc"},
            },
            "demo-tools-pkg @ git+https://example.com/x.git@abc",
            False,
        ),
        (
            {"url": "https://example.com/x.whl", "archive_info": {}},
            "demo-tools-pkg @ https://example.com/x.whl",
            False,
        ),
        ({"url": "file:///build/x", "dir_info": {}}, "demo-tools-pkg==1.2", True),
    ],
)
def test_an_install_from_elsewhere_says_so(site, source, line, warned):
    install(site, "demo-tools-pkg", modules=["demo_tools_pkg"], **source)
    if not (site / "demo_tools_pkg").exists():
        (site / "demo_tools_pkg").mkdir()
    plan = plan_code(["demo_tools_pkg:f"])
    assert plan.requirements == [line] and not plan.copies
    assert bool(plan.warnings) is warned


def test_an_unrelated_distribution_is_not_taken_for_the_owner(mypkg, site):
    """Another project may install a module of the same name."""
    install(site, "stranger", requires=["heavy"])
    (site / "stranger-1.2.dist-info/top_level.txt").write_text("demo_tools_pkg")
    plan = plan_code(["demo_tools_pkg.sub.tools:shout"])
    assert not plan.requirements and "declares no dependencies" in plan.warnings[-1]


def test_an_editable_install_goes_with_its_modules_and_dependencies(
    mypkg, site, tmp_path
):
    root = mypkg.parent
    (root / "demo_helper.py").write_text("def up(text):\n    return text.upper()\n")
    (mypkg / "sub/tools.py").write_text(
        "from demo_helper import up\nfrom demo_lib_pkg import mark\n"
        "def shout(text):\n    return mark(up(text))\n"
    )
    lib = tmp_path / "lib_src/demo_lib_pkg"
    lib.mkdir(parents=True)
    (lib / "__init__.py").write_text("def mark(text):\n    return text + '!'\n")
    sys.path.insert(0, str(lib.parent))
    needs = [
        "other>=1",
        "demo-lib>=1",
        'win; sys_platform == "win32"',
        'x; extra == "y"',
    ]
    names = ["demo_tools_pkg", "demo_helper"]
    install(site, "Demo-Tools", modules=names, requires=needs, **editable(root))
    install(
        site,
        "demo-lib",
        modules=["demo_lib_pkg"],
        requires=["Demo-Tools"],  # in a circle
        **editable(lib.parent),
    )
    try:
        res = scaffold("demo_tools_pkg.sub.tools:shout", tmp_path / "out")
    finally:
        sys.path.remove(str(lib.parent))
    lines = (res.artifact / "requirements.txt").read_text().splitlines()
    assert lines[3:] == ["other>=1", 'win; sys_platform == "win32"']
    assert run_elsewhere(res.artifact, tmp_path) == "HI!"


def test_publishing_again_replaces_what_was_written(mypkg, tmp_path):
    ref, out = "demo_tools_pkg.sub.tools:shout", tmp_path / "out"
    (mypkg / "old.py").write_text("")
    (mypkg / "old.py").chmod(0o444)
    packages = scaffold(ref, out).artifact / "packages"
    (packages / "by_hand.py").write_text("mine")
    scaffold(ref, out)
    (mypkg / "old.py").chmod(0o644)
    (mypkg / "old.py").unlink()
    scaffold(ref, out)
    assert not (packages / "demo_tools_pkg/old.py").exists()
    scaffold("os.path:basename", out)
    assert not (packages / "demo_tools_pkg").exists()
    assert (packages / "by_hand.py").read_text() == "mine"


@pytest.mark.parametrize("step", ["copy", "swap"])
def test_a_copy_that_fails_leaves_the_earlier_scaffold(
    mypkg, tmp_path, monkeypatch, step
):
    ref, out = "demo_tools_pkg.sub.tools:shout", tmp_path / "out"
    artifact = scaffold(ref, out).artifact
    before = sorted(artifact.rglob("*"))

    replace = os.replace

    def full(source, target):
        if step == "swap" and "-new-" not in str(source):
            return replace(source, target)
        raise OSError("disk full")

    monkeypatch.setattr("shutil.copyfile" if step == "copy" else "os.replace", full)
    (mypkg / "new.py").write_text("")
    with pytest.raises(OSError, match="disk full"):
        scaffold(ref, out)
    assert sorted(artifact.rglob("*")) == before


def test_a_folder_made_by_hand_is_not_overwritten(mypkg, tmp_path):
    ref, out = "demo_tools_pkg.sub.tools:shout", tmp_path / "out"
    mine = out / "demo-connector/packages/demo_tools_pkg/mine.txt"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine")
    for dry_run in (True, False):
        with pytest.raises(FileExistsError, match="move it away"):
            scaffold(ref, out, dry_run=dry_run)
    assert mine.read_text() == "mine"


@pytest.fixture(params=[False, True], ids=["found first", "found last"])
def any_order(request, monkeypatch):
    """The order in which distributions are found depends on the path."""
    found = metadata.distributions

    def distributions(**kwargs):
        made = sorted(found(**kwargs), key=lambda d: d.metadata["Name"] or "")
        return made[::-1] if request.param else made

    monkeypatch.setattr(metadata, "distributions", distributions)


def test_a_release_in_a_projects_own_environment_is_a_release(
    tmp_path, monkeypatch, any_order
):
    project = tmp_path / "project"
    site = project / ".venv/lib/site-packages"
    site.mkdir(parents=True)
    monkeypatch.syspath_prepend(str(site))
    install(site, "a-private-project", modules=["private_pkg"], **editable(project))
    install(site, "demo-tools-pkg", modules=["demo_tools_pkg"], version="3.0")
    plan = plan_code(["demo_tools_pkg:f"])
    assert plan.requirements == ["demo-tools-pkg==3.0"] and not plan.copies


def test_a_member_of_a_workspace_is_its_own_project(
    tmp_path, site, monkeypatch, any_order
):
    member = tmp_path / "root/libs/member"
    (member / "member_pkg").mkdir(parents=True)
    (member / "member_pkg/__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(member))
    root = editable(tmp_path / "root")
    install(site, "a-root", modules=["root_pkg"], requires=["other"], **root)
    install(
        site,
        "member",
        modules=["member_pkg"],
        requires=["needed>=1"],
        **editable(member),
    )
    plan = plan_code(["member_pkg:f"])
    assert plan.requirements == ["needed>=1"] and list(plan.modules()) == ["member_pkg"]


def test_dependencies_that_are_on_no_index(mypkg, site):
    git = {
        "url": "https://example.com/m.git",
        "vcs_info": {"vcs": "git", "commit_id": "abc"},
        "subdirectory": "libs/x",
    }
    install(site, "from-git", **git)
    install(site, "from-wheel", url="file:///x.whl", archive_info={})
    install(
        site,
        "demo",
        modules=["demo_tools_pkg"],
        requires=["from-git[fast]>=1; python_version > '3'", "from-wheel"],
        **editable(mypkg.parent),
    )
    plan = plan_code(["demo_tools_pkg:f"])
    assert plan.requirements == [
        "from-git[fast] @ git+https://example.com/m.git@abc#subdirectory=libs/x"
        " ; python_version > '3'",
        "from-wheel==1.2",
    ]
    assert "installed here from a local file" in plan.warnings[0]
    res = scaffold("demo_tools_pkg:f", mypkg.parent / "out")
    assert "apt-get install" in (res.artifact / "Dockerfile").read_text()


def test_a_project_that_does_not_list_its_modules(mypkg, site):
    (mypkg.parent / "demo_other").mkdir()
    (mypkg.parent / "demo_other/__init__.py").write_text("")
    install(site, "another-name", modules=["x"], **editable(mypkg.parent))
    (site / "another_name-1.2.dist-info/top_level.txt").unlink()
    for name in ("demo_single.py", "setup.py"):
        (mypkg.parent / name).write_text("")
    plan = plan_code(["demo_tools_pkg:f"])
    assert list(plan.modules()) == ["demo_tools_pkg"]
    assert "are demo_other, demo_single.py: if" in plan.warnings[-1]
    assert len(plan.warnings) == 1


def test_what_a_project_lists_and_cannot_be_copied_is_said(mypkg, site):
    (mypkg.parent / "demo_shared").mkdir()  # no __init__.py
    (mypkg.parent / "demo_shared/x.py").write_text("")
    both = ["demo_tools_pkg", "demo_shared"]
    install(site, "demo", modules=both, **editable(mypkg.parent))
    plan = plan_code(["demo_tools_pkg:f"])
    assert "'demo_shared' is a folder without an __init__.py" in plan.warnings[-1]


@pytest.mark.skipif(os.name == "nt", reason="links")
def test_a_module_that_is_a_link_is_said(mypkg, site):
    (mypkg.parent / "demo_link").symlink_to(mypkg, target_is_directory=True)
    install(site, "demo", modules=["demo_link"], **editable(mypkg.parent))
    assert "is a link itself" in plan_code(["demo_link:f"]).warnings[0]


def test_every_compiled_file_is_named(mypkg):
    for i in range(7):
        (mypkg / f"ext{i}.so").write_bytes(b"")
    res = scaffold("demo_tools_pkg:f", mypkg.parent / "out")
    said = (res.artifact / "DEPLOY.md").read_text()
    assert all(f"demo_tools_pkg/ext{i}.so" in said for i in range(7))


def test_copies_that_cannot_be_put_back_are_kept(mypkg, tmp_path, monkeypatch):
    out, ref = tmp_path / "out", "demo_tools_pkg:f"
    scaffold(ref, out)
    replace, calls = os.replace, []

    def failing(source, target):
        calls.append(source)
        if len(calls) > 1:
            raise OSError("gone")
        replace(source, target)

    monkeypatch.setattr("os.replace", failing)
    with pytest.raises(OSError, match="could not be put back"):
        scaffold(ref, out)
    assert list(out.glob("demo-connector/.packages-old-*/demo_tools_pkg/__init__.py"))


def test_a_dependency_whose_code_is_not_found_is_said(mypkg, site, tmp_path):
    install(site, "lost", modules=["no_such_code"], **editable(tmp_path / "elsewhere"))
    install(
        site,
        "demo",
        modules=["demo_tools_pkg"],
        requires=["lost>=1"],
        **editable(mypkg.parent),
    )
    plan = plan_code(["demo_tools_pkg:f"])
    assert plan.requirements == ["lost>=1"]
    assert "whose code was not found" in plan.warnings[0]


def test_links_that_lead_elsewhere_are_left_out(mypkg, tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "customers.csv").write_text("x")
    (mypkg / "data").symlink_to(private, target_is_directory=True)
    (mypkg / "table.csv").symlink_to(private / "customers.csv")
    (mypkg / "settings").symlink_to(mypkg / ".env")
    (mypkg / "alias.py").symlink_to(mypkg / "sub/tools.py")
    (mypkg / "sub/up").symlink_to(mypkg, target_is_directory=True)
    plan = plan_code(["demo_tools_pkg:f"])
    assert sorted(plan.copies) == [
        "demo_tools_pkg/__init__.py",
        "demo_tools_pkg/sub/__init__.py",
        "demo_tools_pkg/sub/tools.py",
    ]
    assert "links, which are left out" in plan.warnings[0]


def test_what_deserves_a_look_is_said(mypkg):
    (mypkg / "secrets.json").write_text("{}")
    (mypkg / "fast.so").write_text("")
    (mypkg / "venv").mkdir()
    (mypkg / "venv/pyvenv.cfg").write_text("")
    plan = plan_code(["demo_tools_pkg:f"])
    said = "\n".join(plan.warnings)
    assert plan.look_at == ["demo_tools_pkg/fast.so", "demo_tools_pkg/secrets.json"]
    assert "not Python code" in said and "secrets.json" in said
    assert "compiled for this machine" in said and "fast.so" in said
    assert not any("venv" in rel for rel in plan.copies)


def test_a_module_named_like_the_scaffolds_own_folder_is_refused():
    with pytest.raises(ValueError, match="'server'"):
        plan_code(["server.tools:f"])


def test_a_folder_without_an_init_is_named(tmp_path, monkeypatch):
    (tmp_path / "src/demo_namespace").mkdir(parents=True)
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    assert "without an __init__.py" in plan_code(["demo_namespace.x:f"]).warnings[0]


def test_what_is_not_found_is_said(tmp_path):
    res = scaffold("no_such_module_here:f", tmp_path)
    assert any("'no_such_module_here' was not found" in w for w in res.warnings)
    assert (
        "no_such_module_here' was not found" in (res.artifact / "DEPLOY.md").read_text()
    )


def test_a_scaffold_inside_the_package_does_not_copy_itself(mypkg):
    res = scaffold("demo_tools_pkg.sub.tools:shout", mypkg)
    assert (res.artifact / "packages/demo_tools_pkg/sub/tools.py").is_file()
    assert not (res.artifact / "packages/demo_tools_pkg" / res.artifact.name).exists()


def test_a_single_file_is_copied(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/demo_one_file.py").write_text("def f(): ...\n")
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    res = scaffold("demo_one_file:f", tmp_path / "out")
    assert (res.artifact / "packages/demo_one_file.py").is_file()


# --- what is asked for reaches a spec that is built already --------------------


@pytest.fixture
def spec():
    return IntegrationSpec(
        name="paths",
        tools=["os.path:basename"],
        version="2.0",
        description="Paths.",
        author="Ann",
    )


def test_what_is_given_is_applied_to_a_copy(spec, tmp_path):
    before = IntegrationSpec(**vars(spec))
    made = integration_spec_from(
        spec, name="My Paths", author="Bo", version="0.1.0", description=""
    )
    assert (made.name, made.author, made.version) == ("my-paths", "Bo", "0.1.0")
    assert made.description == "" and made.tools == spec.tools
    res = publish_mcpb(spec, name="other", dest=str(tmp_path))
    assert res.artifact.name == "other.mcpb"
    assert spec == before
    made.tools.append("os.path:dirname")
    assert spec == before
    assert integration_spec_from(spec, name="").name == "paths"


def test_what_is_not_given_stays(spec):
    made = integration_spec_from(spec, name="x")
    assert (made.version, made.description, made.author) == ("2.0", "Paths.", "Ann")
    assert integration_spec_from("os.path:basename").version == "0.1.0"


def test_a_remote_publish_leaves_the_spec_alone(spec, tmp_path):
    res = publish_remote(spec, name="other", dest=str(tmp_path))
    assert res.artifact.name == "other-connector"
    assert (spec.name, spec.auth, spec.deployment) == ("paths", "none", "local-stdio")


# -- small gaps in the copying ------------------------------------------------------


@pytest.mark.parametrize("made", ["nothing", "folder"])
def test_a_listed_server_with_no_code_to_copy_is_a_warning(mypkg, site, made):
    if made == "folder":  # without an __init__.py
        (mypkg.parent / "server").mkdir()
    both = ["server", "demo_tools_pkg"]
    install(site, "demo", modules=both, **editable(mypkg.parent))
    plan = plan_code(["demo_tools_pkg:f"])
    assert list(plan.modules()) == ["demo_tools_pkg"]
    (said,) = plan.warnings
    assert "'server'" in said and "server/__init__.py" in said


@pytest.mark.parametrize("made", ["server.py", "server/__init__.py"])
def test_a_listed_server_with_code_is_refused(mypkg, site, made):
    (mypkg.parent / made).parent.mkdir(exist_ok=True)
    (mypkg.parent / made).write_text("")
    both = ["demo_tools_pkg", "server"]
    install(site, "demo", modules=both, **editable(mypkg.parent))
    with pytest.raises(ValueError, match="rename it"):
        plan_code(["demo_tools_pkg:f"])


@pytest.mark.parametrize("at", [1, 2, 3, 4])
def test_an_interrupt_right_after_a_move_loses_nothing(
    mypkg, tmp_path, monkeypatch, at
):
    ref, out = "demo_tools_pkg.sub.tools:shout", tmp_path / "out"
    artifact = scaffold(ref, out).artifact
    before = {p: p.is_file() and p.read_bytes() for p in artifact.rglob("*")}
    replace, calls = os.replace, []

    def interrupted(source, target):
        replace(source, target)
        calls.append(source)
        if len(calls) == at:
            raise KeyboardInterrupt

    monkeypatch.setattr("os.replace", interrupted)
    (mypkg / "new.py").write_text("")
    with pytest.raises(KeyboardInterrupt):
        scaffold(ref, out)
    assert {p: p.is_file() and p.read_bytes() for p in artifact.rglob("*")} == before


def test_publishing_after_copies_that_could_not_be_put_back(
    mypkg, tmp_path, monkeypatch
):
    ref, out = "demo_tools_pkg.sub.tools:shout", tmp_path / "out"
    packages = scaffold(ref, out).artifact / "packages"
    (packages / "by_hand.py").write_text("mine")
    replace, calls = os.replace, []

    def failing(source, target):
        calls.append(source)
        if len(calls) > 3:  # both earlier ones are out, the new copy is in
            raise OSError("gone")
        replace(source, target)

    with monkeypatch.context() as patched:
        patched.setattr("os.replace", failing)
        with pytest.raises(OSError, match="could not be put back"):
            scaffold(ref, out)
    (mypkg / "new.py").write_text("")
    scaffold(ref, out)
    assert (packages / "demo_tools_pkg/new.py").is_file()
    assert (packages / "by_hand.py").read_text() == "mine"
    assert list(out.glob("demo-connector/.packages-old-*/demo_tools_pkg/__init__.py"))


def test_what_is_made_by_hand_after_a_failure_is_not_overwritten(
    mypkg, tmp_path, monkeypatch
):
    """Only what stands there when the swap fails is known as a publish's."""
    ref, out = "demo_tools_pkg.sub.tools:shout", tmp_path / "out"
    packages = scaffold(ref, out).artifact / "packages"
    replace, calls = os.replace, []

    def failing(source, target):
        calls.append(source)
        if len(calls) > 2:  # both earlier ones are out, nothing is in
            raise OSError("gone")
        replace(source, target)

    with monkeypatch.context() as patched:
        patched.setattr("os.replace", failing)
        with pytest.raises(OSError, match="could not be put back"):
            scaffold(ref, out)
    (packages / "demo_tools_pkg").mkdir()
    (packages / "demo_tools_pkg/mine.txt").write_text("mine")
    with pytest.raises(FileExistsError, match="move it away"):
        scaffold(ref, out)
    assert (packages / "demo_tools_pkg/mine.txt").read_text() == "mine"


@pytest.mark.parametrize("name", ["demo_tools_pkg", "beta"])
@pytest.mark.parametrize("back", [True, False])
def test_what_is_made_by_hand_during_a_publish_is_kept(
    tmp_path, monkeypatch, name, back
):
    """Under the name of an earlier copy, or of a new one; ``back``: moves back work."""

    def plan(version, *modules):
        made = CodePlan()
        for module in modules:
            source = tmp_path / version / f"{module}.py"
            source.parent.mkdir(exist_ok=True)
            source.write_text(version)
            made.copies[f"{module}/__init__.py"] = source
        return made

    dest = tmp_path / "dest"
    dest.mkdir()
    copy_code(plan("v1", "demo_tools_pkg"), dest)
    mine, replace, failed = dest / "packages" / name / "mine.txt", os.replace, []

    def moving(source, target):
        if failed and not back:
            raise OSError("gone")
        if Path(target) == mine.parent:  # somebody was there just before
            mine.parent.mkdir()
            mine.write_text("mine")
            failed.append(target)
        replace(source, target)

    with monkeypatch.context() as patched:
        patched.setattr("os.replace", moving)
        with pytest.raises(OSError):
            copy_code(plan("v2", "demo_tools_pkg", "beta"), dest)
    with pytest.raises(FileExistsError, match="move it away"):
        copy_code(plan("v3", "demo_tools_pkg", "beta"), dest)
    assert mine.read_text() == "mine"
    kept = [p.read_text() for p in dest.rglob("demo_tools_pkg/__init__.py")]
    assert "v1" in kept
    shutil.rmtree(mine.parent)
    copy_code(plan("v3", "demo_tools_pkg", "beta"), dest)
    assert (mine.parent / "__init__.py").read_text() == "v3"


def test_a_second_interrupt_while_putting_back(mypkg, tmp_path, monkeypatch):
    ref, out = "demo_tools_pkg.sub.tools:shout", tmp_path / "out"
    packages = scaffold(ref, out).artifact / "packages"
    replace, calls = os.replace, []

    def interrupted(source, target):
        calls.append(source)
        if len(calls) > 3:
            raise KeyboardInterrupt
        replace(source, target)

    with monkeypatch.context() as patched:
        patched.setattr("os.replace", interrupted)
        with pytest.raises(KeyboardInterrupt, match="see .*packages-old"):
            scaffold(ref, out)
    scaffold(ref, out)
    assert (packages / "demo_tools_pkg/__init__.py").is_file()


def test_a_file_made_by_hand_during_a_publish_is_kept(tmp_path, monkeypatch):
    source = tmp_path / "beta.py"
    source.write_text("v1")
    plan = CodePlan()
    plan.copies["beta.py"] = source
    dest = tmp_path / "dest"
    dest.mkdir()
    mine, copyfile = dest / "packages/beta.py", shutil.copyfile

    def copying(*args):
        mine.parent.mkdir(exist_ok=True)
        mine.write_text("mine")
        return copyfile(*args)

    with monkeypatch.context() as patched:
        patched.setattr("shutil.copyfile", copying)
        with pytest.raises(FileExistsError, match="just now") as told:
            copy_code(plan, dest)
    assert "beta.py" in str(told.value) and mine.read_text() == "mine"
    assert [p.name for p in dest.rglob("*")] == ["packages", "beta.py"]
