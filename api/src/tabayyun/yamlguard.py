"""The guard for YAML that people write (plugin manifests, spec 046; suites, spec 047):
refuse what such a document never needs before anything is built from it.

`plain_yaml` reads the text as events and as a node tree only, so nothing a refused
construct could grow into is ever built. It imports nothing of the application: the plugin
child imports the manifest module too.
"""

from __future__ import annotations

import yaml


class YamlGuardError(ValueError):
    """A construct the guard refuses; the message starts with its line (`line 3: …`)."""


def plain_yaml(text: bytes | str) -> None:
    """Refuse anchors and aliases (a few lines of nested merges of aliases grow to gigabytes
    when the loader expands them, and a size limit on the text does not bound that), merge
    keys, explicit tags, and a key given twice in one mapping.

    Raises:
        YamlGuardError: the construct that is not allowed, with its line.
        yaml.YAMLError: the text is not YAML.
    """
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        line = event.start_mark.line + 1 if event.start_mark is not None else 0
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
            raise YamlGuardError(f"line {line}: anchors and aliases are not allowed")
        if getattr(event, "tag", None) is not None:
            raise YamlGuardError(f"line {line}: tags are not allowed")
        if isinstance(event, yaml.ScalarEvent) and event.value == "<<" and event.implicit[0]:
            raise YamlGuardError(f"line {line}: merge keys are not allowed")
    unique_keys(yaml.compose(text, Loader=yaml.SafeLoader))


def unique_keys(node: yaml.Node | None) -> None:
    """Refuse a mapping that names a key twice, at any depth: the loader would keep the last
    value without a word. Called after aliases are refused, so the tree is finite.

    Raises:
        YamlGuardError: the key and its line.
    """
    stack = [node] if node is not None else []
    while stack:
        current = stack.pop()
        if isinstance(current, yaml.MappingNode):
            seen: set[str] = set()
            for key, value in current.value:
                if isinstance(key, yaml.ScalarNode):
                    if key.value in seen:
                        line = key.start_mark.line + 1
                        raise YamlGuardError(f"line {line}: key `{key.value}` is given twice")
                    seen.add(key.value)
                stack.extend((key, value))
        elif isinstance(current, yaml.SequenceNode):
            stack.extend(current.value)
