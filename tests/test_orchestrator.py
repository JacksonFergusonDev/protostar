import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from protostar.config import TemplateBlueprint, TemplateTask, UserConfig
from protostar.errors import (
    ConfigurationError,
    ExecutionInterruptedError,
    WorkspaceCollisionError,
)
from protostar.intent import (
    AppendContribution,
    PyprojectPayload,
    TemplateOrigin,
    TemplateReference,
)
from protostar.manifest import (
    CollisionStrategy,
    DiagnosticEvent,
    DiagnosticPhase,
    EnvironmentManifest,
    HookRunner,
    Severity,
)
from protostar.models import ExecutionResult, InitRequest
from protostar.modules import (
    AgentsModule,
    BootstrapModule,
    CommitizenModule,
    DockerModule,
    JustModule,
    PreCommitModule,
    PrekModule,
    PythonCore,
    ReadTheDocsModule,
    RuffModule,
    ZensicalModule,
)
from protostar.options import Condition, Term
from protostar.orchestrator import AGENTS_REGION_ID, AGENTS_TARGET, Orchestrator
from protostar.sync_state import SyncState, serialize_state


@pytest.fixture
def mock_config() -> UserConfig:
    return UserConfig()


class DummyModule(BootstrapModule):
    @property
    def name(self):
        return "Dummy"

    def build(self, manifest):
        manifest.filesystem.add_vcs_ignore("dummy_file.txt")
        manifest.filesystem.add_file_injection("dummy_marker.txt", "dummy payload")
        manifest.tasks.add_system_task(["echo", "dummy"])
        manifest.dependencies.add("dummy-pkg")


# ---------------------------------------------------------------------------
# plan() tests
# ---------------------------------------------------------------------------


def test_plan_builds_each_module(tmp_path, monkeypatch, mock_config):
    """plan() should build each module into the manifest."""
    monkeypatch.chdir(tmp_path)
    engine = Orchestrator([DummyModule()], mock_config)

    manifest = engine.plan()

    assert "dummy-pkg" in manifest.dependencies.dependencies


def test_plan_records_collision_without_strategy(tmp_path, monkeypatch, mock_config):
    """plan() exposes collisions without requiring an execution decision."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dummy_marker.txt").write_text("existing content")
    dummy_mod = DummyModule()
    engine = Orchestrator([dummy_mod], mock_config)

    manifest = engine.plan()

    assert Path("dummy_marker.txt") in manifest.collisions
    assert manifest.collision_strategy is None
    with pytest.raises(WorkspaceCollisionError) as exc_info:
        engine.execute(manifest)
    assert exc_info.value.details() == {"paths": ["dummy_marker.txt"]}


def test_plan_force_replace_sets_overwrite_strategy(tmp_path, monkeypatch, mock_config):
    """plan() resolves collisions to OVERWRITE when force_replace=True."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dummy_marker.txt").write_text("existing content")
    dummy_mod = DummyModule()
    engine = Orchestrator(
        [dummy_mod],
        mock_config,
        request=InitRequest(collision_strategy=CollisionStrategy.OVERWRITE),
    )

    manifest = engine.plan()
    assert manifest.collision_strategy == CollisionStrategy.OVERWRITE


def test_plan_force_merge_sets_merge_strategy(tmp_path, monkeypatch, mock_config):
    """plan() resolves collisions to MERGE when force_merge=True."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dummy_marker.txt").write_text("existing content")
    dummy_mod = DummyModule()
    engine = Orchestrator(
        [dummy_mod],
        mock_config,
        request=InitRequest(collision_strategy=CollisionStrategy.MERGE),
    )

    manifest = engine.plan()
    assert manifest.collision_strategy == CollisionStrategy.MERGE
    assert Path("dummy_marker.txt") in manifest.collisions


def test_plan_returns_fresh_manifest_on_each_call(tmp_path, monkeypatch, mock_config):
    """Calling plan() twice must return independent EnvironmentManifest instances."""
    monkeypatch.chdir(tmp_path)
    engine = Orchestrator([], mock_config)

    m1 = engine.plan()
    m2 = engine.plan()

    assert m1 is not m2


def test_plan_rejects_a_template_the_project_does_not_record(
    tmp_path, monkeypatch, mock_config
):
    """plan() fails before any caller can ask about a template switch."""
    monkeypatch.chdir(tmp_path)
    recorded = TemplateReference(TemplateOrigin.BUILT_IN, "api", "a" * 64)
    (tmp_path / "protostar.lock").write_text(
        serialize_state(SyncState("0.9.0", recorded))
    )
    engine = Orchestrator(
        [],
        mock_config,
        request=InitRequest(template_reference=replace(recorded, locator="cli")),
    )

    with pytest.raises(ConfigurationError, match="different template"):
        engine.plan()
    engine.request = InitRequest(template_reference=recorded)
    engine.plan()


def test_plan_injects_blueprint_fields(mocker, mock_config):
    """plan() injects dependencies, directories, and file injections from the blueprint."""
    blueprint = TemplateBlueprint(
        dependencies=["fastapi"],
        dev_dependencies=["pytest"],
        files={"src/main.py": "print('hello')"},
    )
    engine = Orchestrator(
        [], mock_config, request=InitRequest(template_blueprint=blueprint)
    )
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    assert "fastapi" in manifest.dependencies.dependencies
    assert "pytest" in manifest.dependencies.dev_dependencies
    assert "src/main.py" in manifest.filesystem.file_injections


def test_plan_carries_the_files_a_template_task_declares(mocker, mock_config):
    """A template task's owned_files reach the task, so execution journals them."""
    command = ("uv", "run", "nbdime", "config-git", "--enable")
    blueprint = TemplateBlueprint(
        system_tasks=[TemplateTask(("git", "lfs", "install"))],
        post_install_tasks=[TemplateTask(command, (".git/config",))],
    )
    engine = Orchestrator(
        [], mock_config, request=InitRequest(template_blueprint=blueprint)
    )
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    (lfs,) = manifest.tasks.system_tasks
    assert (lfs.command, lfs.owned_files) == (["git", "lfs", "install"], [])
    (nbdime,) = manifest.tasks.post_install_tasks
    assert (nbdime.command, nbdime.owned_files) == (list(command), [".git/config"])


def test_plan_injects_pyproject_injections_from_blueprint(mocker, mock_config):
    """plan() injects pyproject.toml payloads from blueprint.pyproject_injections."""
    blueprint = TemplateBlueprint(dev_dependencies=["test-global-dep"])
    blueprint.pyproject_injections = {
        "custom_key": PyprojectPayload("[tool.custom]\nvalue = true")
    }

    engine = Orchestrator(
        [], mock_config, request=InitRequest(template_blueprint=blueprint)
    )
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    assert "test-global-dep" in manifest.dependencies.dev_dependencies
    assert any(
        "[tool.custom]" in c.content
        for c in manifest.filesystem.structured["pyproject.toml"]
    )


def test_plan_renders_the_built_ins_a_template_left_by_where_they_sit(
    tmp_path, monkeypatch, mock_config
):
    """A payload's placeholders sit inside TOML strings; a file's sit in free text."""
    monkeypatch.chdir(tmp_path)
    name = 'say "hi"'
    blueprint = TemplateBlueprint(files={"README.md": "# <% PROJECT_NAME %>\n"})
    blueprint.pyproject_injections = {
        "named": PyprojectPayload('[tool.custom]\nname = "<% PROJECT_NAME %>"\n')
    }
    blueprint.appends = {
        "NOTES.md": {"named": AppendContribution("named", "<% PROJECT_NAME %>\n")}
    }
    engine = Orchestrator(
        [],
        mock_config,
        request=InitRequest(
            template_blueprint=blueprint, metadata={"project_name": name}
        ),
    )

    manifest = engine.plan()

    assert manifest.filesystem.file_injections["README.md"] == f"# {name}\n"
    [region] = manifest.filesystem.regions["NOTES.md"]
    assert region.content == f"{name}\n"
    [payload] = [
        c
        for c in manifest.filesystem.structured["pyproject.toml"]
        if "tool.custom" in c.content
    ]
    assert tomllib.loads(payload.content)["tool"]["custom"]["name"] == name


def _gated_payload_blueprint() -> TemplateBlueprint:
    blueprint = TemplateBlueprint()
    blueprint.pyproject_injections = {
        "always": PyprojectPayload("[tool.always]\nvalue = true"),
        "lint": PyprojectPayload(
            "[tool.ruff.lint]\nextend-select = ['D']", Condition((Term("ruff"),))
        ),
    }
    return blueprint


def _injected_payloads(manifest):
    return {
        c.producer.rsplit(":", 1)[-1]: c
        for c in manifest.filesystem.structured.get("pyproject.toml", [])
        if c.producer.startswith("template:")
    }


def test_plan_injects_a_tool_bound_payload_while_its_tool_is_active(
    mocker, mock_config
):
    engine = Orchestrator(
        [RuffModule()],
        mock_config,
        request=InitRequest(template_blueprint=_gated_payload_blueprint()),
    )
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    assert {"always", "lint"} <= _injected_payloads(manifest).keys()


def test_plan_skips_a_tool_bound_payload_when_its_tool_is_inactive(mocker, mock_config):
    """`--no-ruff` must not leave ruff configuration behind."""
    engine = Orchestrator(
        [],
        mock_config,
        request=InitRequest(template_blueprint=_gated_payload_blueprint()),
    )
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    payloads = _injected_payloads(manifest)
    assert "always" in payloads
    assert "lint" not in payloads
    assert "[tool.ruff" not in "".join(
        c.content for c in manifest.filesystem.structured["pyproject.toml"]
    )


def test_plan_attributes_a_tool_bound_payload_to_its_tool(mocker, mock_config):
    from protostar.recipe import Tool

    engine = Orchestrator(
        [RuffModule()],
        mock_config,
        request=InitRequest(template_blueprint=_gated_payload_blueprint()),
    )
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    def contributions(identity):
        return [
            c
            for c in manifest.producer_contributions
            if c.path[:3] == ("filesystem", "structured", "pyproject.toml")
            and c.path[-1].endswith(f":{identity}")
        ]

    lint, always = contributions("lint"), contributions("always")

    assert lint
    assert all(c.tool is Tool.RUFF for c in lint)
    assert always
    assert all(c.tool is None for c in always)


def _tool_dependency_blueprint() -> TemplateBlueprint:
    return TemplateBlueprint._parse(
        'dev.dev_dependencies = ["always-dev"]\n'
        '[[optional]]\nrequires = "ruff"\ndev_dependencies = ["ruff-plugin"]\n'
    )


def test_plan_installs_tool_bound_dev_dependencies_while_the_tool_is_active(
    mocker, mock_config
):
    engine = Orchestrator(
        [RuffModule()],
        mock_config,
        request=InitRequest(template_blueprint=_tool_dependency_blueprint()),
    )
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    assert {"always-dev", "ruff-plugin"} <= set(manifest.dependencies.dev_dependencies)


def test_plan_skips_tool_bound_dev_dependencies_when_the_tool_is_inactive(
    mocker, mock_config
):
    """`--no-ruff` must not install packages that only ruff needs."""
    engine = Orchestrator(
        [],
        mock_config,
        request=InitRequest(template_blueprint=_tool_dependency_blueprint()),
    )
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    assert "always-dev" in manifest.dependencies.dev_dependencies
    assert "ruff-plugin" not in manifest.dependencies.dev_dependencies


def test_plan_attributes_tool_bound_dev_dependencies_to_their_tool(mocker, mock_config):
    from protostar.recipe import Tool

    engine = Orchestrator(
        [RuffModule()],
        mock_config,
        request=InitRequest(template_blueprint=_tool_dependency_blueprint()),
    )
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    def tools_for(package):
        return [
            c.tool
            for c in manifest.producer_contributions
            if c.path == ("dependencies", "dev_dependencies", package)
            and c.producer.startswith("template:")
        ]

    assert tools_for("ruff-plugin") == [Tool.RUFF]
    assert tools_for("always-dev") == [None]


def test_plan_produces_clean_blueprint(mocker, mock_config):
    """plan() produces a pure declarative blueprint with no execution diagnostics."""
    engine = Orchestrator([], mock_config)
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    assert manifest.diagnostics == []


# ---------------------------------------------------------------------------
# execute() tests
# ---------------------------------------------------------------------------


def test_execute_calls_system_executor(mocker, mock_config):
    """execute() invokes SystemExecutor.execute() exactly once."""
    mock_executor = mocker.patch("protostar.orchestrator.SystemExecutor")

    engine = Orchestrator([], mock_config)
    mocker.patch.object(Path, "exists", return_value=False)
    manifest = engine.plan()

    result = engine.execute(manifest)

    mock_executor.return_value.execute.assert_called_once()
    assert isinstance(result, ExecutionResult)


def test_execute_returns_touched_paths_and_diagnostics(mocker, mock_config):
    """execute() wraps touched_paths and diagnostics into an ExecutionResult."""
    mock_executor_cls = mocker.patch("protostar.orchestrator.SystemExecutor")
    mock_executor_instance = mock_executor_cls.return_value
    mock_executor_instance.journal.created_paths = frozenset({"pyproject.toml"})
    mock_executor_instance.journal.mutated_paths = frozenset()
    mock_executor_instance.diagnostics = [
        DiagnosticEvent(
            phase=DiagnosticPhase.EXECUTOR, message="something", severity=Severity.INFO
        )
    ]

    engine = Orchestrator([], mock_config)
    mocker.patch.object(Path, "exists", return_value=False)
    manifest = engine.plan()

    result = engine.execute(manifest)

    assert "pyproject.toml" in result.touched_paths
    assert result.diagnostics[0].message == "something"


def test_execute_raises_interrupted_error_on_keyboard_interrupt(mocker, mock_config):
    """execute() converts KeyboardInterrupt to ExecutionInterruptedError."""
    mock_executor_cls = mocker.patch("protostar.orchestrator.SystemExecutor")
    mock_executor_instance = mock_executor_cls.return_value
    mock_executor_instance.journal.created_paths = frozenset({"pyproject.toml"})
    mock_executor_instance.journal.mutated_paths = frozenset()
    mock_executor_instance.execute.side_effect = KeyboardInterrupt
    mock_executor_instance.journal.touched_paths = {"some_file.py"}

    engine = Orchestrator([], mock_config)
    mocker.patch.object(Path, "exists", return_value=False)
    manifest = engine.plan()

    with pytest.raises(ExecutionInterruptedError) as exc_info:
        engine.execute(manifest)

    ctx = exc_info.value.rollback_context
    assert ctx is not None
    assert "some_file.py" in ctx.touched_paths


def test_execute_does_not_rebuild_manifest(mocker, mock_config):
    """execute() never builds the modules again: it takes the manifest as-is."""
    dummy_mod = DummyModule()
    mocker.patch("protostar.orchestrator.SystemExecutor")
    mocker.patch.object(Path, "exists", return_value=False)

    engine = Orchestrator([dummy_mod], mock_config)
    manifest = engine.plan()

    # Remove the task that plan() added, then verify execute doesn't re-add it
    manifest.tasks.system_tasks.clear()

    engine.execute(manifest)

    assert len(manifest.tasks.system_tasks) == 0


# ---------------------------------------------------------------------------
# InitRequest defaults
# ---------------------------------------------------------------------------


def test_init_request_defaults():
    """InitRequest initializes with safe, no-op defaults."""
    req = InitRequest()
    assert req.template_blueprint is None
    assert req.python_version is None
    assert req.collision_strategy is None
    assert req.metadata is None
    assert req.is_external is False
    assert req.is_user_aliased is False


def test_orchestrator_defaults_to_empty_request(mock_config):
    """Orchestrator initialized without a request defaults to a no-op InitRequest."""
    engine = Orchestrator([], mock_config)
    assert isinstance(engine.request, InitRequest)


# ---------------------------------------------------------------------------
# Trust boundary (now belongs in CLI; verified absent from Orchestrator)
# ---------------------------------------------------------------------------


def test_orchestrator_has_no_trust_method(mock_config):
    """Verify that _prompt_remote_trust no longer exists on Orchestrator."""
    engine = Orchestrator([], mock_config)
    assert not hasattr(engine, "_prompt_remote_trust")


def test_orchestrator_has_no_run_method(mock_config):
    """Verify that the monolithic run() method no longer exists on Orchestrator."""
    engine = Orchestrator([], mock_config)
    assert not hasattr(engine, "run")


def test_workspace_collision_error_carries_paths():
    """WorkspaceCollisionError exposes the conflicting paths as a frozenset."""
    paths = frozenset([Path("pyproject.toml"), Path(".python-version")])
    err = WorkspaceCollisionError(paths=paths)
    assert err.paths == paths
    assert "pyproject.toml" in str(err)


def test_plan_metadata_injected_into_manifest(mocker, mock_config):
    """plan() merges request.metadata into the manifest's metadata dict."""
    engine = Orchestrator(
        [],
        mock_config,
        request=InitRequest(metadata={"author_name": "Ada Lovelace"}),
    )
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    assert manifest.metadata.get("author_name") == "Ada Lovelace"


def test_plan_does_not_mutate_filesystem(mocker, mock_config):
    """plan() must produce a purely declarative blueprint without disk writes."""
    engine = Orchestrator([], mock_config)
    mocker.patch.object(Path, "exists", return_value=False)

    manifest = engine.plan()

    # plan() generates declarative structures without execution tracking or side effects
    assert isinstance(manifest, EnvironmentManifest)
    assert not hasattr(manifest.filesystem, "touched_paths")
    assert manifest.diagnostics == []


def test_plan_raises_on_conflicting_hook_runners(mock_config, mocker):
    """plan() must raise ConfigurationError if both PreCommitModule and PrekModule are passed."""
    mocker.patch.object(Path, "exists", return_value=False)
    engine = Orchestrator([PreCommitModule(), PrekModule()], mock_config)

    with pytest.raises(
        ConfigurationError,
        match=r"Cannot use both '--pre-commit' and '--prek' simultaneously",
    ):
        engine.plan()


@pytest.mark.parametrize(
    ("runner", "command", "registry"),
    # prek 0.6 registers its hooks in git's configuration instead.
    [(PrekModule, "prek", [".git/config"]), (PreCommitModule, "pre-commit", [])],
)
def test_plan_hook_install_owns_hook_types_declared_after_the_runner(
    tmp_path, monkeypatch, mock_config, mocker, runner, command, registry
):
    """The hook install owns every script, including types declared by later modules."""
    monkeypatch.chdir(tmp_path)
    mocker.patch("shutil.which", return_value="/usr/bin/git")
    engine = Orchestrator([runner(), CommitizenModule()], mock_config)

    manifest = engine.plan()

    installs = [
        task
        for task in manifest.tasks.post_install_tasks
        if task.command == ["uv", "run", command, "install"]
    ]
    assert len(installs) == 1
    assert installs[0].owned_files == [
        *registry,
        ".git/hooks/commit-msg",
        ".git/hooks/pre-commit",
    ]


def test_plan_raises_on_readthedocs_without_zensical(mock_config, mocker):
    """plan() must raise ConfigurationError if ReadTheDocsModule is passed without ZensicalModule."""
    mocker.patch.object(Path, "exists", return_value=False)
    engine = Orchestrator([ReadTheDocsModule()], mock_config)

    with pytest.raises(
        ConfigurationError,
        match=r"Read the Docs scaffolding requires the Zensical module to be enabled",
    ):
        engine.plan()


def test_plan_allows_readthedocs_with_zensical_order_independent(mock_config, mocker):
    """plan() succeeds when both ReadTheDocsModule and ZensicalModule are enabled, regardless of order."""
    mocker.patch.object(Path, "exists", return_value=False)
    # Register ReadTheDocsModule before ZensicalModule to verify order independence
    engine = Orchestrator([ReadTheDocsModule(), ZensicalModule()], mock_config)
    manifest = engine.plan()

    assert ".readthedocs.yaml" in manifest.filesystem.structured


def test_plan_detects_docker_collision_without_force_flag(
    tmp_path, monkeypatch, mock_config
):
    """plan() raises WorkspaceCollisionError when DockerModule is enabled and Dockerfile exists."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Dockerfile").touch()
    engine = Orchestrator([DockerModule()], mock_config)

    manifest = engine.plan()

    assert Path("Dockerfile") in manifest.collisions


def test_plan_detects_dockerignore_collision_without_force_flag(
    tmp_path, monkeypatch, mock_config
):
    """plan() raises WorkspaceCollisionError when DockerModule is enabled and .dockerignore exists."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".dockerignore").touch()
    engine = Orchestrator([DockerModule()], mock_config)

    manifest = engine.plan()

    assert Path(".dockerignore") in manifest.collisions


def test_plan_ignores_docker_collision_when_docker_disabled(
    tmp_path, monkeypatch, mock_config
):
    """plan() ignores Dockerfile collision when DockerModule is not enabled."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Dockerfile").touch()
    engine = Orchestrator([], mock_config)

    manifest = engine.plan()
    assert manifest.collision_strategy is None
    assert manifest.collisions == frozenset()


def test_plan_resolves_docker_collision_with_force_merge(
    tmp_path, monkeypatch, mock_config
):
    """plan() resolves Docker collision to MERGE when force_merge=True."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Dockerfile").touch()
    engine = Orchestrator(
        [DockerModule()],
        mock_config,
        request=InitRequest(collision_strategy=CollisionStrategy.MERGE),
    )

    manifest = engine.plan()
    assert manifest.collision_strategy == CollisionStrategy.MERGE


def test_plan_detects_license_collision_from_python_core(
    tmp_path, monkeypatch, mock_config
):
    """plan() raises WorkspaceCollisionError when LICENSE exists and an active license is configured."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "LICENSE").touch()
    engine = Orchestrator(
        [PythonCore()],
        mock_config,
        request=InitRequest(metadata={"license": "MIT"}),
    )

    manifest = engine.plan()

    assert Path("LICENSE") in manifest.collisions


def test_plan_ignores_license_collision_when_license_none(
    tmp_path, monkeypatch, mock_config
):
    """plan() does not raise WorkspaceCollisionError when LICENSE exists but license is None."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "LICENSE").touch()
    engine = Orchestrator(
        [PythonCore()],
        mock_config,
        request=InitRequest(metadata={"license": "None"}),
    )

    manifest = engine.plan()
    assert manifest.collision_strategy is None


def test_plan_ignores_docs_directory_collision_when_index_absent(
    tmp_path, monkeypatch, mock_config
):
    """plan() does not treat existing docs/ directory as collision if docs/index.md is absent."""
    monkeypatch.chdir(tmp_path)
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "unrelated.md").touch()

    engine = Orchestrator([ZensicalModule()], mock_config)
    manifest = engine.plan()
    assert manifest.collision_strategy is None


def test_plan_detects_docs_index_collision_from_zensical(
    tmp_path, monkeypatch, mock_config
):
    """plan() raises WorkspaceCollisionError when docs/index.md exists and Zensical is enabled."""
    monkeypatch.chdir(tmp_path)
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "index.md").touch()

    engine = Orchestrator([ZensicalModule()], mock_config)
    manifest = engine.plan()

    assert Path("docs/index.md") in manifest.collisions


def test_plan_detects_commitizen_changelog_collision(
    tmp_path, monkeypatch, mock_config
):
    """plan() raises WorkspaceCollisionError when CHANGELOG.md exists and Commitizen is enabled."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "CHANGELOG.md").touch()

    engine = Orchestrator([CommitizenModule()], mock_config)
    manifest = engine.plan()

    assert Path("CHANGELOG.md") in manifest.collisions


def test_plan_detects_blueprint_files_collision(tmp_path, monkeypatch, mock_config):
    """plan() raises WorkspaceCollisionError when template blueprint files exist on disk."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "README.md").write_text("# Old Readme")

    blueprint = TemplateBlueprint(
        name="test",
        description="test",
        files={"README.md": "# New Readme"},
    )
    engine = Orchestrator(
        [], mock_config, request=InitRequest(template_blueprint=blueprint)
    )

    manifest = engine.plan()

    assert Path("README.md") in manifest.collisions


def test_plan_detects_blueprint_files_collision_with_interpolation(
    tmp_path, monkeypatch, mock_config
):
    """plan() raises WorkspaceCollisionError for interpolated template blueprint filepaths."""
    monkeypatch.chdir(tmp_path)
    pkg_file = tmp_path / "src" / "my_pkg" / "main.py"
    pkg_file.parent.mkdir(parents=True, exist_ok=True)
    pkg_file.touch()

    blueprint = TemplateBlueprint(
        name="test",
        description="test",
        files={"src/<% PACKAGE_NAME %>/main.py": "print('hello')"},
    )
    engine = Orchestrator(
        [],
        mock_config,
        request=InitRequest(
            template_blueprint=blueprint, metadata={"package_name": "my_pkg"}
        ),
    )

    manifest = engine.plan()

    assert Path("src/my_pkg/main.py") in manifest.collisions


# ---------------------------------------------------------------------------
# AGENTS.md
# ---------------------------------------------------------------------------


class LintCommandModule(BootstrapModule):
    @property
    def name(self):
        return "Lint Command"

    def build(self, manifest):
        manifest.tooling.just_lint_commands.append("uv run lint-tool .")


class PrekRunnerModule(BootstrapModule):
    @property
    def name(self):
        return "Prek Runner"

    def build(self, manifest):
        manifest.tooling.set_hook_runner(HookRunner.PREK)


def _agents_region(manifest):
    regions = manifest.filesystem.regions[AGENTS_TARGET]
    return next(r for r in regions if r.id == AGENTS_REGION_ID)


def test_plan_renders_agents_md_from_every_module(tmp_path, monkeypatch, mock_config):
    """The guide sees commands from modules that build after AgentsModule."""
    monkeypatch.chdir(tmp_path)
    engine = Orchestrator(
        [AgentsModule(), LintCommandModule(), PrekRunnerModule()], mock_config
    )

    content = _agents_region(engine.plan()).content

    assert content.startswith("# Agent Guide")
    assert "uv run lint-tool ." in content
    assert "prek runs the hooks" in content


def test_plan_agents_md_follows_just(tmp_path, monkeypatch, mock_config):
    monkeypatch.chdir(tmp_path)
    engine = Orchestrator(
        [AgentsModule(), LintCommandModule(), JustModule()], mock_config
    )

    content = _agents_region(engine.plan()).content

    assert "`just lint`" in content
    assert "uv run lint-tool ." not in content


def test_plan_omits_agents_md_unless_enabled(tmp_path, monkeypatch, mock_config):
    monkeypatch.chdir(tmp_path)
    manifest = Orchestrator([LintCommandModule()], mock_config).plan()

    assert AGENTS_TARGET not in manifest.filesystem.regions


def test_plan_attributes_agents_md_to_its_tool(tmp_path, monkeypatch, mock_config):
    from protostar.recipe import Tool

    monkeypatch.chdir(tmp_path)
    manifest = Orchestrator([AgentsModule()], mock_config).plan()

    region = [
        c
        for c in manifest.producer_contributions
        if c.path == ("filesystem", "regions", AGENTS_TARGET, AGENTS_REGION_ID)
    ]
    assert [(c.producer, c.tool) for c in region] == [
        ("module:AgentsModule", Tool.AGENTS)
    ]


def test_plan_places_template_agents_regions_after_the_guide(
    tmp_path, monkeypatch, mock_config
):
    monkeypatch.chdir(tmp_path)
    blueprint = TemplateBlueprint(
        appends={
            AGENTS_TARGET: {
                "conventions": AppendContribution("conventions", "## Conventions")
            }
        }
    )
    engine = Orchestrator(
        [AgentsModule()],
        mock_config,
        request=InitRequest(template_blueprint=blueprint),
    )

    regions = engine.plan().filesystem.regions[AGENTS_TARGET]

    assert regions[0].id == AGENTS_REGION_ID
    assert regions[1].id.endswith(":conventions")


def test_plan_rejects_a_template_file_that_replaces_agents_md(
    tmp_path, monkeypatch, mock_config
):
    monkeypatch.chdir(tmp_path)
    blueprint = TemplateBlueprint(files={AGENTS_TARGET: "# Ours"})
    engine = Orchestrator(
        [AgentsModule()],
        mock_config,
        request=InitRequest(template_blueprint=blueprint),
    )

    with pytest.raises(ConfigurationError):
        engine.plan()


def test_plan_reports_an_existing_agents_md_as_a_collision(
    tmp_path, monkeypatch, mock_config
):
    monkeypatch.chdir(tmp_path)
    Path(AGENTS_TARGET).write_text("# Team notes\n")

    manifest = Orchestrator([AgentsModule()], mock_config).plan()

    assert Path(AGENTS_TARGET) in manifest.collisions


def _declares_readme(manifest):
    return any(
        'readme = "README.md"' in c.content
        for c in manifest.filesystem.structured["pyproject.toml"]
    )


@pytest.mark.parametrize(
    ("on_disk", "from_template", "declared"),
    [(False, False, False), (True, False, True), (False, True, True)],
)
def test_the_readme_is_declared_only_while_the_project_has_one(
    tmp_path, monkeypatch, mock_config, mocker, on_disk, from_template, declared
):
    """A readme pyproject.toml names but nothing creates breaks the build backend."""
    monkeypatch.chdir(tmp_path)
    mocker.patch("shutil.which", return_value="/usr/bin/tool")
    if on_disk:
        Path("README.md").write_text("# Mine\n")
    blueprint = TemplateBlueprint()
    if from_template:
        blueprint.files = {"README.md": "# Demo\n"}
    engine = Orchestrator(
        [PythonCore()], mock_config, request=InitRequest(template_blueprint=blueprint)
    )

    assert _declares_readme(engine.plan()) is declared
