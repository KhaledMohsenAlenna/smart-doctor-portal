"""Architecture rules behind the bonus items, checked automatically so a refactor cannot silently break them.

1A Blueprints in domain packages, 1B application factory with separate configurations, 1C Repository layer
(no SQL outside daos/), 1D Strategy / Adapter / Singleton.
"""
import ast
from pathlib import Path

import pytest

from backend.adapters.embedding import EmbeddingStrategy, GeminiEmbedder, HashEmbedder, OpenAIEmbedder
from backend.adapters.messaging import MessageSender, OutboxSender, SmtpSender
from backend.app import blueprint_table, create_app, load_config
from backend.controllers import DOMAIN_PACKAGES, discover_blueprints

BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"


# ---------- 1A ----------
def test_every_domain_package_contributes_blueprints():
    packages = {package for package, _ in discover_blueprints()}
    assert packages == set(DOMAIN_PACKAGES)
    names = [blueprint.name for _, blueprint in discover_blueprints()]
    assert len(names) == len(set(names))  # no duplicate blueprint names
    assert {"auth", "booking", "doctor", "management", "ops"} <= set(names)


def test_no_controller_module_left_in_the_flat_package():
    assert sorted(path.name for path in (BACKEND / "controllers").glob("*.py")) == ["__init__.py"]


# ---------- 1B ----------
def test_factory_builds_isolated_apps_per_configuration(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", "sqlite:///:memory:")
    first = create_app("testing")
    second = create_app("testing")
    assert first is not second
    assert first.extensions["database"] is not second.extensions["database"]
    assert first.config["TESTING"] and first.config["LLM_PROVIDER"] == "none"
    first.extensions["database"].dispose()
    second.extensions["database"].dispose()


def test_configurations_differ_and_production_needs_a_secret(monkeypatch):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    assert load_config("development")["DEBUG"] is True
    assert load_config("testing")["TESTING"] is True and load_config("development")["TESTING"] is False
    with pytest.raises(RuntimeError):
        load_config("production")
    monkeypatch.setenv("SECRET_KEY", "x" * 32)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    production = load_config("production")
    assert production["DEBUG"] is False and production["SESSION_COOKIE_SECURE"] is True
    with pytest.raises(ValueError):
        load_config("staging")


# ---------- 1C ----------
def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            yield node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name


@pytest.mark.parametrize("layer", ["controllers", "services"])
def test_controllers_and_services_never_import_sqlalchemy(layer):
    offenders = [str(path.relative_to(BACKEND)) for path in (BACKEND / layer).rglob("*.py")
                 if any(module.startswith("sqlalchemy") for module in _imports(path))]
    assert offenders == []


def test_controllers_never_import_the_repository_layer_directly():
    offenders = [str(path.relative_to(BACKEND)) for path in (BACKEND / "controllers").rglob("*.py")
                 if any(".daos" in module or module.startswith("daos") for module in _imports(path))]
    assert offenders == []


# ---------- 1D ----------
def test_strategy_and_adapter_hierarchies():
    assert all(issubclass(cls, EmbeddingStrategy) for cls in (HashEmbedder, GeminiEmbedder, OpenAIEmbedder))
    assert all(issubclass(cls, MessageSender) for cls in (OutboxSender, SmtpSender))


def test_production_refuses_to_start_without_its_database(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "x" * 32)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        load_config("production")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    assert load_config("production")["DATABASE_URL"] == "sqlite:///:memory:"


def test_blueprints_command_lists_every_package(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", "sqlite:///:memory:")
    app = create_app("testing")
    try:
        output = app.test_cli_runner().invoke(args=["blueprints"]).output
        rows = blueprint_table(app)
        assert {package for package, *_ in rows} == set(DOMAIN_PACKAGES)
        assert all(routes > 0 for *_, routes in rows)
        assert ("patient", "booking_api") in {(package, name) for package, name, *_ in rows}
        for package in DOMAIN_PACKAGES:
            assert package in output
        # every route outside the few core pages (/, /health, language switch, static) belongs to a blueprint
        loose = {rule.endpoint for rule in app.url_map.iter_rules() if "." not in rule.endpoint}
        assert len(loose) <= 6, loose
    finally:
        app.extensions["database"].dispose()
