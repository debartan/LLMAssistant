import json
import sys
from pathlib import Path

import pytest

from pocket_brain.protocol import messages as M
from pocket_brain.protocol.catalogue import ALL_TYPES, discrepancies, load_schema, schema_dir
from pocket_brain.protocol.schema_check import SchemaError, validate

BRAIN_DIR = Path(__file__).resolve().parents[1]
PROTOCOL_MD = BRAIN_DIR.parent / "docs" / "PROTOCOL.md"


def test_catalogue_schemas_and_document_agree():
    assert PROTOCOL_MD.is_file()
    assert discrepancies(PROTOCOL_MD) == []


@pytest.mark.parametrize("kind", ALL_TYPES)
def test_example_validates_and_decodes(kind: str):
    schema = load_schema(kind)
    assert schema["$schema"].endswith("draft-07/schema#")
    assert schema["properties"]["t"] == {"const": kind}
    for example in schema["examples"]:
        validate(example, schema)
        msg = M.from_dict(example)
        assert not isinstance(msg, M.Unknown)
        assert msg.T == kind
        # what we re-encode must still satisfy the schema
        validate(json.loads(msg.encode()), schema)


def test_validator_rejects_bad_instances():
    schema = load_schema("ev.key")
    with pytest.raises(SchemaError):
        validate({"t": "ev.key", "sid": 1, "key": "sideways"}, schema)
    with pytest.raises(SchemaError):
        validate({"t": "ev.key", "sid": 1}, schema)
    with pytest.raises(SchemaError):
        validate({"t": "ev.key", "sid": "1", "key": "up"}, schema)
    with pytest.raises(SchemaError):
        validate({"t": "text.append", "sid": 1, "text": "x" * 241}, load_schema("text.append"))


def test_schema_files_match_the_generator():
    sys.path.insert(0, str(BRAIN_DIR / "tools"))
    import gen_schemas  # noqa: E402

    for kind in ALL_TYPES:
        on_disk = json.loads((schema_dir() / f"{kind.replace('.', '_')}.json").read_text(encoding="utf-8"))
        assert on_disk == gen_schemas.build(kind), f"{kind}: schema file is stale; run tools/gen_schemas.py"
