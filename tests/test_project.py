import json
import subprocess
import tomllib
from unittest.mock import Mock

import pytest

from aigear.project import Project


@pytest.fixture
def lock(monkeypatch):
    def write_lock(cmd, *, cwd, check):
        (cwd / "uv_env/uv.lock").write_text("version = 1", encoding="utf-8")

    run = Mock(side_effect=write_lock)
    monkeypatch.setattr("aigear.project.shutil.which", lambda _: "uv")
    monkeypatch.setattr("aigear.project.subprocess.run", run)
    monkeypatch.setattr("aigear.project.version", lambda _: "1.2.3")
    return run


def test_project_init_creates_scaffold_and_preserves_user_files(
    tmp_path, monkeypatch, lock
):
    monkeypatch.chdir(tmp_path)
    project = Project("demo", ["v1", "v2"])
    project.init()
    root = tmp_path / "demo"
    for version in ("v1", "v2"):
        for step in ("fetch_data", "preprocessing", "training", "model_service"):
            assert (root / "src/pipelines" / version / step).is_dir()
    assert (root / "cloudbuild/cloudbuild.yaml").stat().st_size > 0
    dockerfile = root / "Dockerfile.pl"
    dockerfile.write_text("user dockerfile", encoding="utf-8")
    hook = root / ".git/hooks/pre-commit"
    assert b"\r\n" not in hook.read_bytes()
    hook.write_text("user hook", encoding="utf-8")
    workspace = root / "uv_env"
    assert not (project._template_path / "uv_env/pyproject.toml").exists()
    assert not (workspace / "pyproject.toml.j2").exists()
    (workspace / "pyproject.toml").write_text("custom", encoding="utf-8")
    (workspace / "uv.lock").write_text("original", encoding="utf-8")
    assert project.init()
    lock.assert_called_once_with(
        ["uv", "lock", "--project", "uv_env"], cwd=root, check=True
    )
    assert (workspace / "pyproject.toml").read_text() == "custom"
    assert (workspace / "uv.lock").read_text() == "original"
    assert dockerfile.read_text(encoding="utf-8") == "user dockerfile"
    assert hook.read_text(encoding="utf-8") == "user hook"


def test_project_cli_trims_pipeline_versions(monkeypatch):
    from aigear.cli import project_cli

    constructor = Mock()
    monkeypatch.setattr(project_cli, "Project", constructor)
    monkeypatch.setattr(
        "sys.argv", ["aigear-init", "--name", "demo", "--pipeline_versions", "v1, v2"]
    )
    project_cli.project_init()
    constructor.assert_called_once_with(
        name="demo", pipeline_versions=["v1", "v2"], dev=False
    )
    constructor.return_value.init.assert_called_once()


def test_workspace_defaults(tmp_path, lock):
    assert Project(str(tmp_path), ["v1"]).init()
    workspace = tmp_path / "uv_env"
    common = tomllib.loads((workspace / "pyproject.toml").read_text())
    assert common["project"]["dependencies"] == ["aigear==1.2.3"]
    assert common["tool"]["uv"]["workspace"]["members"] == ["pl", "ms"]
    assert "sources" not in common["tool"]["uv"]
    assert not list(tmp_path.glob("requirements*"))
    assert not (tmp_path / "wheels").exists()
    assert "uv lock" in (tmp_path / "README.md").read_text(encoding="utf-8")
    for member in ("pl", "ms"):
        data = tomllib.loads((workspace / member / "pyproject.toml").read_text())
        assert data["project"]["name"] == f"aigear-{member}"
        assert (
            data["project"]["requires-python"]
            == common["project"]["requires-python"]
            == ">=3.12,<3.13"
        )
        assert "aigear-common" in data["project"]["dependencies"]
        assert data["tool"]["uv"]["sources"]["aigear-common"] == {"workspace": True}
        docker = (tmp_path / f"Dockerfile.{member}").read_text()
        assert f"--package aigear-{member} --locked --no-dev" in docker
        assert "COPY uv_env/ /uv_env/" in docker
        assert docker.count("@sha256:") == 2
        assert ".whl" not in docker
        assert "requirements_" not in docker


@pytest.mark.parametrize("missing", [True, False])
def test_lock_failure_preserves_scaffold(tmp_path, monkeypatch, capsys, lock, missing):
    from aigear.cli.project_cli import project_init

    if missing:
        monkeypatch.setattr("aigear.project.shutil.which", lambda _: None)
    else:
        lock.side_effect = subprocess.CalledProcessError(1, ["uv", "lock"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["aigear-init"])
    with pytest.raises(SystemExit) as error:
        project_init()
    assert error.value.code == 1
    assert "uv lock --project uv_env" in capsys.readouterr().err
    root = tmp_path / "template_project"
    assert (root / "uv_env/ms/pyproject.toml").is_file()
    assert not (root / "uv_env/uv.lock").exists()
    assert (root / "src/pipelines/pipeline_version_1/training").is_dir()


@pytest.mark.parametrize(
    "missing", ["pyproject.toml", "pl/pyproject.toml", "ms/pyproject.toml", "uv.lock"]
)
def test_build_checks_context(tmp_path, lock, monkeypatch, missing):
    from aigear.deploy.gcp import artifacts_image

    monkeypatch.setattr(artifacts_image.AppConfig, "pipelines", lambda: {})
    assert Project(str(tmp_path)).init()
    docker = str(tmp_path / "Dockerfile.pl")
    artifacts_image._validate_dockerfile_venvs(docker, False, str(tmp_path))
    path = tmp_path / "uv_env" / missing
    path.unlink()
    with pytest.raises(ValueError) as error:
        artifacts_image._validate_dockerfile_venvs(docker, False, str(tmp_path))
    assert str(path) in str(error.value)


@pytest.mark.parametrize("versions", [None, ["release_v2", "v1"]])
def test_pipeline_names_match_sample_and_compose(tmp_path, lock, versions):
    assert Project(str(tmp_path), versions).init()
    names = versions or ["pipeline_version_1"]
    sample = json.loads((tmp_path / "env.sample.json").read_text())
    assert list(sample["pipelines"]) == names
    assert sample["project_name"] == tmp_path.name
    for name, settings in sample["pipelines"].items():
        for step in ("fetch_data", "preprocessing", "training", "model_service"):
            key = "model_class_path" if step == "model_service" else "pipeline_step"
            assert settings[step][key].startswith(f"src.pipelines.{name}.{step}.")
    for role in ("pl", "ms"):
        compose = (tmp_path / f"docker-compose-{role}.yml").read_text()
        assert f'"--version", "{names[0]}"' in compose
        assert "logistic_regression" not in compose


def test_retry_missing_lock_preserves_custom_manifests(tmp_path, lock, monkeypatch):
    project = Project(str(tmp_path))
    with monkeypatch.context() as patch:
        patch.setattr("aigear.project.shutil.which", lambda _: None)
        assert not project.init()
    member = tmp_path / "uv_env/pl/pyproject.toml"
    updated = member.read_text().replace(
        '"aigear-common",', '"aigear-common", "pandas",'
    )
    member.write_text(updated)
    assert project.init()
    assert member.read_text() == updated
    assert project.init()
    lock.assert_called_once()


def test_incomplete_workspace_does_not_lock(tmp_path, lock, capsys):
    project = Project(str(tmp_path))
    assert project.init()
    (tmp_path / "uv_env/uv.lock").unlink()
    (tmp_path / "uv_env/pl/pyproject.toml").unlink()
    assert not project.init()
    assert "Missing workspace file" in capsys.readouterr().err
    lock.assert_called_once()


@pytest.mark.parametrize(
    "file,old,new",
    [
        ("pyproject.toml", "[project]", "[project"),
        ("pyproject.toml", '["pl", "ms"]', '["pl"]'),
        ("pl/pyproject.toml", '"aigear-common",', '"other",'),
        ("ms/pyproject.toml", "workspace = true", "workspace = false"),
        ("ms/pyproject.toml", "aigear-ms", "wrong-service"),
        ("ms/pyproject.toml", ">=3.12,<3.13", ">=3.13"),
        ("pl/pyproject.toml", ">=3.12,<3.13", "not-a-version"),
        ("pyproject.toml", ">=3.12,<3.13", "!=3.12.16"),
    ],
)
def test_invalid_workspace_rejected_before_build(tmp_path, lock, file, old, new):
    from aigear.deploy.gcp.artifacts_image import _validate_dockerfile_venvs

    assert Project(str(tmp_path)).init()
    path = tmp_path / "uv_env" / file
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(ValueError) as error:
        _validate_dockerfile_venvs(str(tmp_path / "Dockerfile.ms"), True, str(tmp_path))
    assert str(path) in str(error.value)


@pytest.mark.parametrize(
    "build", ["0.1.1.dev179+g3b03f47f8.d20261216", "1.2.dev0", "1.2+local"]
)
def test_normal_cli_locks_published_release_from_development_build(
    tmp_path, monkeypatch, capsys, lock, build
):
    from aigear.cli.project_cli import project_init

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("aigear.project.version", lambda _: build)
    monkeypatch.setattr(
        "sys.argv", ["aigear-init", "--name", "demo", "--pipeline_versions", "v1,v2"]
    )
    root = tmp_path / "demo"
    for _ in range(2):
        project_init()
        output = capsys.readouterr()
        assert not output.err
        assert "Automatic locking skipped" not in output.out
        assert (root / "uv_env/uv.lock").is_file()
    manifest = tomllib.loads((root / "uv_env/pyproject.toml").read_text())
    assert manifest["project"]["dependencies"] == ["aigear"]
    assert "sources" not in manifest["tool"]["uv"]
    assert (root / "src/pipelines/v2/training").is_dir()
    lock.assert_called_once()


def test_published_training_steps(tmp_path, lock):
    def write_lock(cmd, *, cwd, check):
        (cwd / "uv_env/uv.lock").write_text(
            '[[package]]\nname="aigear"\nversion="0.2.1"\n'
        )

    lock.side_effect = write_lock
    assert Project(str(tmp_path), ["v1", "v2"]).init()
    compose = (tmp_path / "docker-compose-pl.yml").read_text()
    for step in ("fetch_data", "preprocessing", "training"):
        assert f"workflow --version v1 --step {step}" in compose


@pytest.mark.parametrize("build", ["1.2.3", "1.2.dev1+local"])
def test_dev_defers_source_and_lock(tmp_path, monkeypatch, capsys, lock, build):
    from aigear.cli.project_cli import project_init

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("aigear.project.version", lambda _: build)
    monkeypatch.setattr("sys.argv", ["aigear-init", "--name", "demo", "--dev"])
    project_init()
    output = capsys.readouterr().out
    assert output.index("uv_env/pyproject.toml") < output.index(
        "uv lock --project uv_env"
    )
    root = tmp_path / "demo"
    path = root / "uv_env/pyproject.toml"
    manifest = tomllib.loads(path.read_text())
    assert manifest["project"]["dependencies"] == ["aigear"]
    assert manifest["tool"]["uv"]["sources"] == {}
    for source in ("../../../aigear", "../wheels/aigear-0.3.0-py3-none-any.whl"):
        entry = f'aigear = {{ path = "{source}" }}'
        configured = tomllib.loads(path.read_text().replace("# " + entry, entry))
        assert configured["tool"]["uv"]["sources"]["aigear"]["path"] == source
    assert not (root / "uv_env/uv.lock").exists()
    path.write_text("custom manifest")
    (root / "uv_env/uv.lock").write_text("existing lock")
    project_init()
    assert path.read_text() == "custom manifest"
    assert (root / "uv_env/uv.lock").read_text() == "existing lock"
    lock.assert_not_called()
