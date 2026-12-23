import pytest

from footnote import catalog, querylog, seed


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="session")
def base_home(tmp_path_factory):
    """A seeded home directory shared by read-only tests."""
    home = tmp_path_factory.mktemp("mc-home")
    seed.build(home / "warehouse.db")
    querylog.write_log(home / "query_log.jsonl", querylog.build_synthetic_log(catalog.load_catalog()))
    return home


@pytest.fixture
def home(tmp_path):
    """A fresh seeded home for tests that write state (proposals, overlay, traces)."""
    seed.build(tmp_path / "warehouse.db")
    querylog.write_log(
        tmp_path / "query_log.jsonl",
        querylog.build_synthetic_log(catalog.load_catalog()),
    )
    return tmp_path


@pytest.fixture(scope="session")
def metrics():
    return catalog.load_catalog()
