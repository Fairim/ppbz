import json
from pathlib import Path

import pytest

from app.b1_core.models import InputDocument

FIXTURES = Path(__file__).parent / "fixtures" / "verified"


@pytest.fixture
def order_doc() -> InputDocument:
    return InputDocument.model_validate(json.loads((FIXTURES / "prikaz_15k.json").read_text("utf-8")))
