"""One source for an LLM output shape: a pydantic model yields both the JSON schema sent to the
provider and the validation of the reply. `json_schema` flattens pydantic's output to the plain
shape providers accept (no titles, no $defs/$ref); `parse` maps ValidationError to ProviderError."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from .base import ProviderError

STRICT = ConfigDict(strict=True, extra="forbid")


class OutputModel(BaseModel):
    """Base for output models: strict types (no str->int or int->bool coercion), no extra keys."""
    model_config = STRICT


def _strip_titles(node: Any) -> Any:
    # `title` is dropped only where it is schema metadata, never a property literally named title
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k == "properties" and isinstance(v, dict):
                out[k] = {n: _strip_titles(s) for n, s in v.items()}
            elif k == "title":
                continue
            else:
                out[k] = _strip_titles(v)
        return out
    if isinstance(node, list):
        return [_strip_titles(v) for v in node]
    return node


def json_schema(model: type[BaseModel]) -> dict:
    raw = model.model_json_schema()
    defs = raw.get("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return inline(defs[node["$ref"].rsplit("/", 1)[-1]])
            return {k: inline(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [inline(v) for v in node]
        return node

    out = _strip_titles(inline(raw))
    assert isinstance(out, dict)
    return out


def parse(model: type[BaseModel], raw, what: str) -> BaseModel:
    try:
        return model.model_validate(raw)
    except ValidationError as e:
        fields = sorted({".".join(str(p) for p in err["loc"]) or "<root>" for err in e.errors()})
        raise ProviderError(f"{what} output invalid in {', '.join(fields)}: "
                            f"{e.errors()[0]['msg']}") from None
