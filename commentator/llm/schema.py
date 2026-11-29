from typing import Any

# Anthropic rejects a structured-output schema with more than 16 union-typed (e.g. nullable) fields.
MAX_UNION_PARAMS = 16


def _union_count(node: Any) -> int:
    if isinstance(node, dict):
        own = isinstance(node.get("type"), list) or "anyOf" in node
        return int(own) + sum(_union_count(v) for v in node.values())
    if isinstance(node, list):
        return sum(_union_count(v) for v in node)
    return 0


def _fit_unions(node: Any) -> Any:
    """Turns nullable strings into plain strings, where "" stands for null. The booth's readers
    already skip an empty line exactly as they skip a null one, so the reply means the same."""
    if isinstance(node, dict):
        if node.get("type") == ["string", "null"]:
            return {**node, "type": "string", "description": "empty string for none"}
        return {k: _fit_unions(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_fit_unions(v) for v in node]
    return node
