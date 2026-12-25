"""Turn a learned contract into Pydantic v2 models.

Field names come from someone else's API, so nothing is written into the
generated source unless it is a checked identifier or an escaped literal.
"""

import builtins
import json
import keyword
import re

from pydantic import BaseModel

from app.engine.schema import MAP_KEY, Shape

_SCALARS = {"boolean": "bool", "integer": "int", "null": "None", "number": "float", "string": "str"}
_FORMATS = {"date": "date", "date-time": "datetime", "uuid": "UUID"}
_IMPORTED = {"Any", "BaseModel", "ConfigDict", "Field", "UUID", "date", "datetime"}
# A field with one of these names would hide the type from the fields after it.
# Other built-in names, such as "id" and "type", are safe to keep.
_RESERVED_FIELDS = set(dir(BaseModel)) | _IMPORTED | set(_SCALARS.values()) | {"dict", "list"}


def _field_name(key: str) -> str:
    name = re.sub(r"[^0-9a-zA-Z_]", "_", key).strip("_") or "field"
    if name[0].isdigit():
        name = f"field_{name}"
    if keyword.iskeyword(name) or name in _RESERVED_FIELDS or name.startswith("model_"):
        name = f"{name}_"
    return name


def _class_name(key: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", key))
    name = "".join(w[:1].upper() + w[1:] for w in words) or "Model"
    return f"Model{name}" if name[0].isdigit() else name


class _Generator:
    def __init__(self) -> None:
        self.classes: list[str] = []
        self.names: set[str] = {*_IMPORTED, *dir(builtins)}

    def _unique(self, name: str) -> str:
        candidate, n = name, 2
        while candidate in self.names:
            candidate, n = f"{name}{n}", n + 1
        self.names.add(candidate)
        return candidate

    def annotation(self, shape: Shape | None, name: str) -> str:
        if shape is None:
            return "Any"
        parts = []
        for json_type in shape["types"]:
            if json_type == "object":
                parts.append(self._object(shape, name))
            elif json_type == "array":
                parts.append(f"list[{self.annotation(shape['items'], f'{name}Item')}]")
            elif json_type == "string":
                parts.append(_FORMATS.get(shape["format"], "str"))
            else:
                parts.append(_SCALARS[json_type])
        parts.sort(key=lambda part: part == "None")
        return " | ".join(parts)

    def _object(self, shape: Shape, name: str) -> str:
        if not shape["props"]:
            return "dict[str, Any]"
        if set(shape["props"]) == {MAP_KEY}:
            return f"dict[str, {self.annotation(shape['props'][MAP_KEY]['shape'], f'{name}Value')}]"

        name = self._unique(name)
        lines, used = [], set()
        for key, field in shape["props"].items():
            if key == MAP_KEY:
                continue
            attr = _field_name(key)
            while attr in used:
                attr += "_"
            used.add(attr)
            hint = self.annotation(field["shape"], _class_name(key))
            if not field["required"] and "None" not in hint.split(" | "):
                hint += " | None"
            args = [] if field["required"] else ["default=None"]
            if attr != key:
                args.append(f"alias={json.dumps(key)}")
            default = f" = Field({', '.join(args)})" if attr != key else "" if field["required"] else " = None"
            lines.append(f"    {attr}: {hint}{default}")
        # Children are generated first, so every name exists before it is used.
        config = "    model_config = ConfigDict(populate_by_name=True)\n\n" if any("alias=" in x for x in lines) else ""
        self.classes.append(f"class {name}(BaseModel):\n{config}" + "\n".join(lines))
        return name


def to_pydantic(shape: Shape, root: str = "ApiResponse") -> str:
    gen = _Generator()
    root = _class_name(root)
    annotation = gen.annotation(shape, root)
    blocks = [
        "from datetime import date, datetime\nfrom typing import Any\nfrom uuid import UUID\n\n"
        "from pydantic import BaseModel, ConfigDict, Field",
        *gen.classes,
    ]
    if annotation != root:
        alias = root if root not in gen.names else f"{root}Root"
        blocks.append(f"{alias} = {annotation}")
    return "\n\n\n".join(blocks) + "\n"
