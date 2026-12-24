"""The scaffold of a remote connector carries the code of its tools."""

import json
import os
import subprocess
import sys

import pytest

from coact import IntegrationSpec, integration_spec_from, publish_mcpb, publish_remote
from coact.shipped_code import plan_code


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


def test_a_copy_that_fails_leaves_the_earlier_scaffold(mypkg, tmp_path, monkeypatch):
    ref, out = "demo_tools_pkg.sub.tools:shout", tmp_path / "out"
    artifact = scaffold(ref, out).artifact
    before = sorted(artifact.rglob("*"))

    def full(*_):
        raise OSError("disk full")

    monkeypatch.setattr("shutil.copyfile", full)
    with pytest.raises(OSError, match="disk full"):
        scaffold(ref, out)
    assert sorted(artifact.rglob("*")) == before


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
        "demo_tools_pkg/alias.py",
        "demo_tools_pkg/sub/__init__.py",
        "demo_tools_pkg/sub/tools.py",
    ]
    assert "4 files links that lead elsewhere" in plan.warnings[0]


def test_what_deserves_a_look_is_said(mypkg):
    (mypkg / "secrets.json").write_text("{}")
    (mypkg / "fast.so").write_text("")
    (mypkg / "venv").mkdir()
    (mypkg / "venv/pyvenv.cfg").write_text("")
    plan = plan_code(["demo_tools_pkg:f"])
    said = "\n".join(plan.warnings)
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
