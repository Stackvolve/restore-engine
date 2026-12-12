from __future__ import annotations

from typing import Any

from starlette.testclient import TestClient


def test_version_public(main_module: Any) -> None:
    client = TestClient(main_module.app)
    r = client.get("/version")
    assert r.status_code == 200
    data = r.json()
    assert data.get("version")
    assert data.get("name")


_ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent


def _version_file() -> str:
    return (_ROOT / "VERSION").read_text(encoding="utf-8").strip()


def test_version_comes_from_version_file(main_module: Any, monkeypatch: Any) -> None:
    monkeypatch.delenv("RESTORE_ENGINE_VERSION", raising=False)
    assert main_module.app_version() == _version_file()
    monkeypatch.setenv("RESTORE_ENGINE_VERSION", "9.9.9-build")
    assert main_module.app_version() == "9.9.9-build"


def test_version_file_is_semver() -> None:
    import re

    assert re.fullmatch(r"\d+\.\d+\.\d+", _version_file())


def test_compose_image_tag_default_matches_version_file() -> None:
    """Compose cannot read VERSION, so its pinned default must be bumped with it."""
    import re

    compose = (_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    tags = re.findall(r"RESTORE_ENGINE_IMAGE_TAG:-([^}]+)\}", compose)
    assert tags, "docker-compose.yml should pin a default image tag"
    assert set(tags) == {_version_file()}
