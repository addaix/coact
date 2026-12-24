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


def install(package, *, where, requires=(), direct_url=None):
    """Metadata as an installer writes it."""
    info = where / "demo_tools_pkg-1.2.dist-info"
    info.mkdir(parents=True)
    lines = ["Metadata-Version: 2.1", "Name: demo-tools-pkg", "Version: 1.2"]
    lines += [f"Requires-Dist: {line}" for line in requires]
    (info / "METADATA").write_text("\n".join(lines) + "\n")
    (info / "top_level.txt").write_text("demo_tools_pkg\n")
    if direct_url:
        (info / "direct_url.json").write_text(json.dumps(direct_url))


def test_local_code_is_copied_and_runs_elsewhere(mypkg, tmp_path):
    res = scaffold("demo_tools_pkg.sub.tools:shout", tmp_path / "out")
    copied = res.artifact / "packages/demo_tools_pkg"
    assert (copied / "sub/tools.py").is_file()
    assert not (copied / ".env").exists() and not (copied / "__pycache__").exists()
    assert "COPY packages ./packages" in (res.artifact / "Dockerfile").read_text()
    assert "`demo_tools_pkg`" in (res.artifact / "DEPLOY.md").read_text()
    assert any("declares no dependencies" in w for w in res.warnings)
    # the generated app, with a stand-in for py2mcp, on a machine without the source
    stub = tmp_path / "stub/py2mcp"
    stub.mkdir(parents=True)
    (stub / "__init__.py").write_text("")
    (stub / "http.py").write_text(
        "import importlib\n"
        "def mk_http_app(refs, **kw):\n"
        "    module, name = refs[0].split(':')\n"
        "    return getattr(importlib.import_module(module), name)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(stub.parent)}
    done = subprocess.run(
        [sys.executable, "-S", "-c", "from server.app import app; print(app('hi'))"],
        cwd=res.artifact,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "HI", done.stderr


def test_a_dry_run_names_the_copy_and_makes_none(mypkg, tmp_path):
    res = scaffold("demo_tools_pkg.sub.tools:shout", tmp_path / "out", dry_run=True)
    assert "packages/demo_tools_pkg" in res.files
    assert not (tmp_path / "out").exists()


def test_the_standard_library_needs_nothing(tmp_path):
    res = scaffold("os.path:basename", tmp_path)
    assert not (res.artifact / "packages").exists()
    assert "packages" not in (res.artifact / "Dockerfile").read_text()
    assert "{" not in (res.artifact / "Dockerfile").read_text().replace("${PORT}", "")


def test_an_installed_release_is_a_requirement(tmp_path, monkeypatch):
    site = tmp_path / "site-packages"
    (site / "demo_tools_pkg").mkdir(parents=True)
    (site / "demo_tools_pkg/__init__.py").write_text("def f(): ...\n")
    install(None, where=site, requires=["other>=1"])
    monkeypatch.syspath_prepend(str(site))
    plan = plan_code(["demo_tools_pkg:f"])
    assert plan.requirements == ["demo-tools-pkg==1.2"]
    assert not plan.copies and not plan.warnings


def test_an_editable_install_is_copied_with_its_dependencies(
    mypkg, tmp_path, monkeypatch
):
    site = tmp_path / "site-packages"
    needs = ["other>=1", "win; sys_platform == 'win32'", 'docs; extra == "docs"']
    install(mypkg, where=site, requires=needs, direct_url={"url": "file:///x"})
    monkeypatch.syspath_prepend(str(site))
    plan = plan_code(["demo_tools_pkg.sub.tools:shout"])
    assert list(plan.copies) == ["demo_tools_pkg"] and not plan.warnings
    assert plan.requirements == needs[:2]


def test_a_dependency_installed_from_a_local_source_is_said(
    mypkg, tmp_path, monkeypatch
):
    """The name may mean something else on the index, or nothing."""
    site = tmp_path / "site-packages"
    local = {"url": "file:///x"}
    install(mypkg, where=site, requires=["demo_lib>=1"], direct_url=local)
    lib = site / "demo_lib-1.0.dist-info"
    lib.mkdir()
    (lib / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: demo-lib\nVersion: 1.0\n"
    )
    monkeypatch.syspath_prepend(str(site))
    assert not plan_code(["demo_tools_pkg:f"]).warnings
    (lib / "direct_url.json").write_text(json.dumps(local))
    plan = plan_code(["demo_tools_pkg:f"])
    assert plan.requirements == ["demo_lib>=1"]
    assert "'demo_lib>=1' is installed here from a local source" in plan.warnings[0]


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


def test_what_is_not_given_stays(spec):
    made = integration_spec_from(spec, name="x")
    assert (made.version, made.description, made.author) == ("2.0", "Paths.", "Ann")
    assert integration_spec_from("os.path:basename").version == "0.1.0"


def test_a_remote_publish_leaves_the_spec_alone(spec, tmp_path):
    res = publish_remote(spec, name="other", dest=str(tmp_path))
    assert res.artifact.name == "other-connector"
    assert (spec.name, spec.auth, spec.deployment) == ("paths", "none", "local-stdio")
