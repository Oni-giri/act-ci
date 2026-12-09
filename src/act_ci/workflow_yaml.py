"""Read workflow YAML the way act reads it, or refuse it.

Act-CI checks workflows with PyYAML, but act reads them with Go's yaml.v3. Where the two could
read the same file differently, a check could pass on what Act-CI sees while act runs something
else. So this reader refuses:

- YAML tags (``!!binary``, ``!!str``, ``!foo``, ``%TAG`` shorthands): yaml.v3 turns
  ``!!binary b3B0aW9ucw==`` into the key ``options``, PyYAML into bytes.
- Mapping keys that aren't text, merge keys (``<<``), and repeated keys.
- Unusual line breaks (NEL, LS, PS), a byte order mark after the start, and NUL.
- Several documents in one file, and files that expand to too many values (alias bombs).

Mapping keys and values are returned as their text exactly as written (``on`` stays ``"on"``,
``1`` stays ``"1"``), like yaml.v3 gives them to act's string fields; only ``null``, ``~`` and
empty values become ``None``. Anchors and aliases are fine: both libraries expand them alike.
"""

from __future__ import annotations

from typing import Any

MAX_YAML_VALUES = 200_000
_NULL_TAG = "tag:yaml.org,2002:null"
_MERGE_TAG = "tag:yaml.org,2002:merge"
_UNUSUAL_CHARACTERS = {
    "\x85": "an unusual line break (NEL)",
    " ": "an unusual line break (LS)",
    " ": "an unusual line break (PS)",
    "\x00": "a NUL character",
}


class WorkflowRefused(Exception):
    """A workflow Act-CI can't check safely, or that asks for access it can't have."""


def load_workflow_yaml(text: str) -> Any:
    """Parse one workflow file, or raise ``WorkflowRefused``."""
    try:
        import yaml
    except ImportError:  # pragma: no cover - PyYAML comes with uvicorn[standard]
        raise WorkflowRefused("Can't check workflows: PyYAML isn't installed") from None

    for char, what in _UNUSUAL_CHARACTERS.items():
        if char in text:
            raise WorkflowRefused(f"A workflow contains {what}")
    if "﻿" in text[1:]:
        raise WorkflowRefused("A workflow contains a byte order mark after its start")

    class Loader(yaml.SafeLoader):
        def compose_node(self, parent: Any, index: Any) -> Any:
            event = self.peek_event()
            if getattr(event, "tag", None) is not None:
                raise WorkflowRefused(f"A workflow uses the YAML tag {event.tag!r}")
            return super().compose_node(parent, index)

    loader = None
    try:
        # The reader refuses control characters (such as ESC) here, before parsing; act's YAML
        # library refuses them too.
        loader = Loader(text)
        node = loader.get_single_node()
    except WorkflowRefused:
        raise
    except yaml.reader.ReaderError as exc:
        char = exc.character
        code = f"U+{char:04X}" if isinstance(char, int) else repr(char)
        raise WorkflowRefused(
            f"A workflow contains a character YAML doesn't allow ({code}, such as a control "
            "character); write it as an escape sequence such as \\e in a double-quoted string"
        ) from None
    except yaml.YAMLError as exc:
        raise WorkflowRefused(f"A workflow isn't valid YAML: {type(exc).__name__}") from None
    except RecursionError:
        raise WorkflowRefused("A workflow is nested too deeply") from None
    finally:
        if loader is not None:
            loader.dispose()
    budget = [MAX_YAML_VALUES]
    try:
        return _to_python(node, budget, yaml)
    except RecursionError:
        raise WorkflowRefused("A workflow is nested too deeply") from None


def _to_python(node: Any, budget: list[int], yaml: Any) -> Any:
    budget[0] -= 1
    if budget[0] < 0:
        raise WorkflowRefused("A workflow has too many values to check")
    if node is None:
        return None
    if isinstance(node, yaml.ScalarNode):
        return None if node.tag == _NULL_TAG else str(node.value)
    if isinstance(node, yaml.SequenceNode):
        return [_to_python(item, budget, yaml) for item in node.value]
    if isinstance(node, yaml.MappingNode):
        result: dict[str, Any] = {}
        for key_node, value_node in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                raise WorkflowRefused("A workflow uses a key that isn't text")
            if key_node.tag == _MERGE_TAG:
                raise WorkflowRefused("A workflow uses a merge key (<<)")
            key = str(key_node.value)
            if key in result:
                raise WorkflowRefused(f"A workflow repeats the key {key!r}")
            result[key] = _to_python(value_node, budget, yaml)
        return result
    raise WorkflowRefused("A workflow has a value Act-CI can't read")  # pragma: no cover
