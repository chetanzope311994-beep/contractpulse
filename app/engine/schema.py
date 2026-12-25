"""Learn the shape of JSON payloads.

A shape is a plain, JSON-serialisable dict:

    {"types": ["object"], "format": None, "props": {...}, "items": None}

* ``types``  sorted JSON type names seen at this position
* ``format`` string format shared by every string seen here, else None
* ``props``  name -> {"required": bool, "shape": shape} for objects
* ``items``  one shape describing every array element, None if none were seen

``merge`` is commutative, associative and idempotent, so samples can be folded
in any order and the learned contract is always the same.
"""

import re
from typing import Any

Shape = dict[str, Any]

MAX_DEPTH = 32
MAP_KEY = "*"

_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_FORMATS = (
    ("uuid", _UUID),
    ("date-time", re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})")),
    ("date", _DATE),
    ("uri", re.compile(r"https?://\S+", re.I)),
    ("email", re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")),
)


def _shape(json_type: str) -> Shape:
    return {"types": [json_type], "format": None, "props": {}, "items": None}


def _is_data_key(key: str) -> bool:
    """True when a key looks like an id or date, so it is data and not a field name."""
    return bool(key.isdigit() or _UUID.fullmatch(key) or _DATE.fullmatch(key))


def normalise_types(types: set[str]) -> list[str]:
    """Every integer is also a number, so {integer, number} is just number."""
    return sorted(types - {"integer"} if "number" in types else types)


def infer(value: Any, depth: int = 0) -> Shape:
    if value is None:
        return _shape("null")
    if isinstance(value, bool):  # must precede int: bool is a subclass of int
        return _shape("boolean")
    if isinstance(value, int):
        return _shape("integer")
    if isinstance(value, float):
        return _shape("number")
    if isinstance(value, str):
        shape = _shape("string")
        shape["format"] = next((name for name, rx in _FORMATS if rx.fullmatch(value)), None)
        return shape

    if isinstance(value, list):
        shape = _shape("array")
        if depth < MAX_DEPTH:
            for element in value:
                shape["items"] = merge(shape["items"], infer(element, depth + 1))
        return shape

    shape = _shape("object")
    if depth >= MAX_DEPTH:
        return shape
    if value and all(_is_data_key(key) for key in value):
        merged = None
        for element in value.values():
            merged = merge(merged, infer(element, depth + 1))
        shape["props"][MAP_KEY] = {"required": False, "shape": merged}
        return shape
    for key, element in value.items():
        shape["props"][key] = {"required": True, "shape": infer(element, depth + 1)}
    return shape


def merge(a: Shape | None, b: Shape | None) -> Shape | None:
    """Smallest shape that describes everything ``a`` and ``b`` describe."""
    if a is None or b is None:
        return b if a is None else a

    if "string" in a["types"] and "string" in b["types"]:
        fmt = a["format"] if a["format"] == b["format"] else None
    else:
        fmt = a["format"] or b["format"]

    both_objects = "object" in a["types"] and "object" in b["types"]
    props = {}
    for key in sorted(a["props"].keys() | b["props"].keys()):
        left, right = a["props"].get(key), b["props"].get(key)
        if left and right:
            props[key] = {
                "required": left["required"] and right["required"],
                "shape": merge(left["shape"], right["shape"]),
            }
        else:
            only = left or right
            # Missing from an object we did see means the field is optional.
            props[key] = {**only, "required": only["required"] and not both_objects}

    return {
        "types": normalise_types({*a["types"], *b["types"]}),
        "format": fmt,
        "props": props,
        "items": merge(a["items"], b["items"]),
    }


def to_json_schema(shape: Shape | None) -> dict[str, Any]:
    if shape is None:
        return {}
    out: dict[str, Any] = {
        "type": shape["types"][0] if len(shape["types"]) == 1 else list(shape["types"])
    }
    if shape["format"]:
        out["format"] = shape["format"]
    if "array" in shape["types"] and shape["items"]:
        out["items"] = to_json_schema(shape["items"])
    if "object" in shape["types"]:
        fields = {k: v for k, v in shape["props"].items() if k != MAP_KEY}
        if fields:
            out["properties"] = {k: to_json_schema(v["shape"]) for k, v in fields.items()}
        required = [k for k, v in fields.items() if v["required"]]
        if required:
            out["required"] = required
        if MAP_KEY in shape["props"]:
            out["additionalProperties"] = to_json_schema(shape["props"][MAP_KEY]["shape"])
    return out
