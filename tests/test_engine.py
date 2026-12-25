import itertools
import json
import random

import pytest
from pydantic import TypeAdapter, ValidationError

from app.engine.codegen import to_pydantic
from app.engine.diff import BREAKING, RISKY, SAFE, adopt, diff
from app.engine.schema import infer, merge, to_json_schema


def learn(*samples):
    shape = None
    for sample in samples:
        shape = merge(shape, infer(sample))
    return shape


def found(before, after):
    return {(c.kind, c.path, c.severity) for c in diff(infer(before), infer(after))}


def random_json(rng, depth=0):
    kinds = ["null", "bool", "int", "float", "str", "fmt"] + (["list", "dict"] * 2 if depth < 3 else [])
    kind = rng.choice(kinds)
    if kind == "list":
        return [random_json(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    if kind == "dict":
        names = ["id", "name", "user_name", "userName", "total", "class", "1", "2024-01-01"]
        return {k: random_json(rng, depth + 1) for k in rng.sample(names, rng.randint(0, 4))}
    return {
        "null": None,
        "bool": True,
        "int": 3,
        "float": 1.5,
        "str": "hello",
        "fmt": rng.choice(["2024-01-01", "a@b.co", "2024-01-01T10:00:00Z"]),
    }[kind]


# --- learning ---------------------------------------------------------------


def test_fields_missing_from_some_samples_are_optional():
    shape = learn({"id": 1, "note": "x"}, {"id": 2})
    assert shape["props"]["id"]["required"] is True
    assert shape["props"]["note"]["required"] is False


def test_array_elements_are_merged_into_one_shape():
    item = infer([{"id": 1}, {"id": 2, "tag": None}])["items"]
    assert item["props"]["tag"] == {"required": False, "shape": infer(None)}


def test_bool_is_not_an_integer():
    assert infer(True)["types"] == ["boolean"]


def test_id_like_keys_are_treated_as_a_map():
    assert found({"101": {"qty": 1}}, {"999": {"qty": 5}, "12": {"qty": 2}}) == set()


def test_merge_order_never_changes_the_contract():
    rng = random.Random(7)
    for _ in range(300):
        samples = [infer(random_json(rng)) for _ in range(3)]
        results = []
        for a, b, c in itertools.permutations(samples):
            results += [merge(merge(a, b), c), merge(a, merge(b, c))]
        assert all(r == results[0] for r in results)
        assert merge(results[0], results[0]) == results[0]


# --- comparing --------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ({"a": 1, "zip": "x"}, {"a": 1}, {("field_removed", "zip", BREAKING)}),
        ({"a": 1}, {"a": 1, "b": 2}, {("field_added", "b", SAFE)}),
        ({"a": 1}, {"a": "1"}, {("type_changed", "a", BREAKING)}),
        ({"a": 1}, {"a": 1.5}, {("number_widened", "a", RISKY)}),
        ({"a": 1.5}, {"a": 1}, set()),
        ({"a": "x"}, {"a": None}, {("became_nullable", "a", RISKY)}),
        ({"a": None}, {"a": "x"}, {("type_learned", "a", SAFE)}),
        ({"a": "2024-01-01"}, {"a": "01/01/2024"}, {("format_changed", "a", RISKY)}),
        ({"user_name": "x"}, {"userName": "x"}, {("field_renamed", "user_name", BREAKING)}),
        ([{"a": 1}], [{"a": 1}, {}], {("became_optional", "[].a", RISKY)}),
        ({"items": [{"a": 1}]}, {"items": []}, set()),
        ({"a": {"b.c": 1}}, {"a": {}}, {("field_removed", 'a["b.c"]', BREAKING)}),
    ],
)
def test_change_detection(before, after, expected):
    assert found(before, after) == expected


def test_missing_optional_field_is_not_reported():
    assert diff(learn({"id": 1, "note": "x"}, {"id": 2}), infer({"id": 3})) == []


def test_rename_also_reports_a_type_change():
    kinds = {c.kind for c in diff(infer({"price": 1}), infer({"price_usd": 1.5}))}
    assert kinds == {"field_renamed", "number_widened"}


def test_a_contract_accepts_every_sample_it_learned_from():
    rng = random.Random(11)
    for _ in range(500):
        samples = [random_json(rng) for _ in range(3)]
        contract = learn(*samples)
        for sample in samples:
            assert [c for c in diff(contract, infer(sample)) if c.severity != SAFE] == []


def test_accepting_a_response_leaves_nothing_to_report():
    rng = random.Random(13)
    for _ in range(1000):
        base = learn(random_json(rng), random_json(rng))
        seen = infer(random_json(rng))
        assert diff(adopt(base, seen), seen) == []


def test_accepting_keeps_known_optional_fields():
    base = learn({"id": 1, "note": "x"}, {"id": 2})
    assert "note" in adopt(base, infer({"id": "abc"}))["props"]


# --- export -----------------------------------------------------------------


def load_model(shape, name="Order"):
    scope = {}
    exec(to_pydantic(shape, name), scope)  # noqa: S102 - source generated in this test
    return TypeAdapter(scope[name])


def test_generated_models_accept_real_payloads_and_reject_bad_ones():
    sample = {
        "id": 7,
        "class": "gold",
        "created-at": "2024-01-01T10:00:00Z",
        "json": True,
        "date": "2024-01-01",
        "int": None,
        "list": [1],
        "lines": [{"sku": "A", "qty": 1}, {"sku": "B"}],
        'odd"]\nkey': None,
    }
    assert "    id: int\n" in to_pydantic(learn(sample))
    model = load_model(learn(sample))
    model.validate_python(sample)
    with pytest.raises(ValidationError):
        model.validate_python({**sample, "id": "seven"})


def test_generated_code_always_runs():
    rng = random.Random(17)
    for _ in range(300):
        sample = random_json(rng)
        load_model(infer(sample)).validate_python(sample)


def test_json_schema_export():
    schema = to_json_schema(learn({"id": 1, "tags": ["a"]}, {"id": None}))
    assert schema["required"] == ["id"]
    assert schema["properties"]["id"]["type"] == ["integer", "null"]
    assert schema["properties"]["tags"]["items"] == {"type": "string"}
    json.dumps(schema)
