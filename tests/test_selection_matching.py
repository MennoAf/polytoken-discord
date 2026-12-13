"""Selection autocomplete warm-up and typed-name matching."""

from types import SimpleNamespace

import pytest

from polytoken_discord.engine import Engine
from polytoken_discord.runtime_types import RuntimeIncompatible

from test_engine_lifecycle import open_engine

pytestmark = pytest.mark.asyncio


class CatalogOption:
    def __init__(self, name):
        self.name = name
        self.label = name
        self.description = None


@pytest.mark.asyncio
async def test_autocomplete_warms_a_cold_cache(tmp_path, monkeypatch):
    engine, store, runtime, project = await open_engine(tmp_path)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    try:
        assert engine._catalogs.get(sid) is None

        catalog = SimpleNamespace(
            models=[CatalogOption("codex/gpt-6-astra"), CatalogOption("zai/glm-5.3-flash")],
            facets=[CatalogOption("build")],
            epoch="epoch-one",
        )

        async def fake_selection_info(channel_id):
            engine._catalogs[sid] = catalog
            return {"session_id": sid, "catalog": catalog}

        monkeypatch.setattr(engine, "selection_info", fake_selection_info)
        choices = await engine.cached_selection_choices(20, "model")
        assert [choice.name for choice in choices] == [
            "codex/gpt-6-astra",
            "zai/glm-5.3-flash",
        ]
        # The cache stays warm for subsequent autocomplete calls.
        choices = await engine.cached_selection_choices(20, "facet")
        assert [choice.name for choice in choices] == ["build"]
    finally:
        engine._stopping = True
        await store.close()


@pytest.mark.asyncio
async def test_autocomplete_swallows_cold_cache_failures(tmp_path, monkeypatch):
    engine, store, runtime, project = await open_engine(tmp_path)
    binding = await store.pin(10, 20, "alpha", str(project))
    try:

        async def failing_selection_info(channel_id):
            raise RuntimeError("daemon unreachable")

        monkeypatch.setattr(engine, "selection_info", failing_selection_info)
        assert await engine.cached_selection_choices(20, "model") == []
    finally:
        engine._stopping = True
        await store.close()


def test_match_selection_is_case_insensitive_and_returns_canonical():
    options = [
        CatalogOption("codex/gpt-6-astra"),
        CatalogOption("zai/glm-5.3-flash"),
    ]
    assert (
        Engine._match_selection(options, "model", "Codex/GPT-6-Astra")
        == "codex/gpt-6-astra"
    )
    assert Engine._match_selection(options, "model", "  zai/glm-5.3-flash ") == "zai/glm-5.3-flash"


def test_match_selection_error_lists_available_names():
    options = [CatalogOption(f"model-{i}") for i in range(10)]
    with pytest.raises(ValueError) as excinfo:
        Engine._match_selection(options, "model", "astra 6.3")
    message = str(excinfo.value)
    assert "model-0" in message and "model-7" in message
    assert "model-8" not in message
    assert "full picker" in message
