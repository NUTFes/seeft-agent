from pathlib import Path

import pytest

from seeft_normalize.pipeline import LOCAL_CONFIG, build_schema

DATA = Path(__file__).resolve().parents[1] / "docs"


@pytest.fixture(scope="session")
def schema():
    """44th 1日目晴れの実データ。実名を含み git 管理外なので、なければ skip する。"""
    if not (DATA / LOCAL_CONFIG).exists():
        pytest.skip("44th の実データがない")
    return build_schema(str(DATA), "1日目", "晴れ")
