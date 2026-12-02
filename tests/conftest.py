import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "demo"
DATA = DEMO / "data"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """A fresh copy of the demo installation, reading the demo data folder."""
    h = tmp_path / "home"
    shutil.copytree(DEMO / "home", h, ignore=shutil.ignore_patterns("audit"))
    (h / "sources.yaml").write_text(f"files:\n  allowed_paths: ['{DATA}']\n")
    return h


@pytest.fixture
def engine(home: Path):
    from lumi.engine import LumiEngine
    return LumiEngine(home)


def src(name: str, obj: str):
    from lumi.contracts import SourceRef
    return SourceRef(system="file", object=obj, path=str(DATA / name))


@pytest.fixture
def accounts():
    return src("hubspot_companies.csv", "account"), src("salesforce_accounts.csv", "account")


@pytest.fixture
def deals():
    return src("hubspot_deals.csv", "deal"), src("salesforce_opportunities.csv", "deal")
