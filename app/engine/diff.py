"""Compare a learned contract with a new response, from the consumer's side.

Severity answers one question: could code that reads this API stop working?

* breaking  a field it relies on is gone, renamed, or has another type
* risky     it may now get null, a decimal, a missing field or a new format
* safe      additions that existing readers can ignore
"""

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from app.engine.schema import MAP_KEY, Shape, normalise_types

BREAKING, RISKY, SAFE = "breaking", "risky", "safe"
SEVERITY_RANK = {SAFE: 0, RISKY: 1, BREAKING: 2}
RENAME_THRESHOLD = 0.55


@dataclass(frozen=True)
class Change:
    kind: str
    severity: str
    path: str
    message: str
    before: str = ""
    after: str = ""

    @property
    def fingerprint(self) -> str:
        return "|".join((self.kind, self.path, self.before, self.after))


def join(path: str, key: str) -> str:
    if re.fullmatch(r"[\w*-]+", key):
        return f"{path}.{key}" if path else key
    return f'{path}["{key}"]'


def describe(shape: Shape) -> str:
    text = " | ".join(shape["types"])
    return f"{text} ({shape['format']})" if shape["format"] else text


def _family(shape: Shape) -> set[str]:
    return {"number" if t == "integer" else t for t in shape["types"] if t != "null"}


def _find_renames(removed: dict[str, Shape], added: dict[str, Shape]) -> dict[str, str]:
    """Pair removed fields with similar added ones, best match first."""

    def plain(name: str) -> str:
        return re.sub(r"[\W_]", "", name).lower()

    scored = []
    for old, old_shape in removed.items():
        for new, new_shape in added.items():
            if _family(old_shape) != _family(new_shape):
                continue
            score = SequenceMatcher(None, plain(old), plain(new)).ratio()
            if score >= RENAME_THRESHOLD:
                scored.append((-score, old, new))

    pairs: dict[str, str] = {}
    for _, old, new in sorted(scored):
        if old not in pairs and new not in pairs.values():
            pairs[old] = new
    return pairs


def _compare_types(base: Shape, seen: Shape, path: str) -> list[Change]:
    where = path or "The response"
    known = set(base["types"])
    if "number" in known:
        known.add("integer")
    new = set(seen["types"]) - known
    before, after = describe(base), describe(seen)
    changes = []

    if new and base["types"] == ["null"]:
        return [Change("type_learned", SAFE, path, f"{where} was always null and now has a value", before, after)]
    if "null" in new:
        changes.append(Change("became_nullable", RISKY, path, f"{where} can now be null", before, after))
        new.discard("null")
    if "number" in new and "integer" in base["types"]:
        changes.append(Change("number_widened", RISKY, path, f"{where} can now be a decimal", before, after))
        new.discard("number")
    if new:
        changes.append(Change("type_changed", BREAKING, path, f"{where} changed type", before, after))
    if (
        "string" in base["types"]
        and "string" in seen["types"]
        and base["format"]
        and base["format"] != seen["format"]
    ):
        changes.append(Change("format_changed", RISKY, path, f"{where} changed text format", before, after))
    return changes


def diff(base: Shape, seen: Shape, path: str = "") -> list[Change]:
    changes = _compare_types(base, seen, path)

    if "object" in base["types"] and "object" in seen["types"]:
        old, new = base["props"], seen["props"]
        removed = {k: old[k]["shape"] for k in old if k not in new and old[k]["required"]}
        added = {k: new[k]["shape"] for k in new if k not in old}
        renames = _find_renames(removed, added)

        for key, shape in removed.items():
            here = join(path, key)
            if key in renames:
                target = renames[key]
                changes.append(
                    Change("field_renamed", BREAKING, here, f"{here} looks renamed to {target}", key, target)
                )
                changes += diff(shape, added[target], join(path, target))
            else:
                changes.append(Change("field_removed", BREAKING, here, f"{here} was removed", describe(shape)))
        for key, shape in added.items():
            if key not in renames.values():
                here = join(path, key)
                changes.append(Change("field_added", SAFE, here, f"{here} was added", "", describe(shape)))
        for key in old.keys() & new.keys():
            here = join(path, key)
            if old[key]["required"] and not new[key]["required"]:
                changes.append(
                    Change("became_optional", RISKY, here, f"{here} is sometimes missing", "required", "optional")
                )
            changes += diff(old[key]["shape"], new[key]["shape"], here)

    if "array" in base["types"] and "array" in seen["types"] and base["items"] and seen["items"]:
        changes += diff(base["items"], seen["items"], f"{path}[]")

    return sorted(changes, key=lambda c: (-SEVERITY_RANK[c.severity], c.path, c.kind))


def adopt(base: Shape, seen: Shape) -> Shape:
    """Next contract once a person accepts ``seen``.

    Guarantees ``diff(adopt(base, seen), seen) == []`` while keeping optional
    fields and nullability that this one response happened not to show.
    """
    known = set(base["types"])
    if set(seen["types"]) <= known | ({"integer"} if "number" in known else set()):
        types = known
    else:
        types = set(seen["types"]) | (known & {"null"})
        if "integer" in types and "number" in known:
            types.add("number")

    if "string" not in seen["types"]:
        fmt = base["format"] if "string" in types else None
    elif "string" in base["types"] and base["format"] is None:
        fmt = None
    else:
        fmt = seen["format"]

    props: dict = {}
    if "object" in types:
        if "object" not in seen["types"]:
            props = base["props"]
        else:
            for key, field in seen["props"].items():
                old = base["props"].get(key)
                props[key] = field if old is None else {
                    "required": old["required"] and field["required"],
                    "shape": adopt(old["shape"], field["shape"]),
                }
            for key, field in base["props"].items():
                if key not in props and not field["required"]:
                    props[key] = field

    items = None
    if "array" in types:
        items = adopt(base["items"], seen["items"]) if base["items"] and seen["items"] else (
            seen["items"] or base["items"]
        )
    return {
        "types": normalise_types(types),
        "format": fmt,
        "props": dict(sorted(props.items())),
        "items": items,
    }


__all__ = ["BREAKING", "MAP_KEY", "RISKY", "SAFE", "SEVERITY_RANK", "Change", "adopt", "describe", "diff", "join"]
