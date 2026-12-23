r"""The tags of a historian publish target (spec 085, ADR-0033): the shape of its config,
which tag a series is written to, and whether a tag is one a series is read from.

A `pi_web_api` or `opc_ua` target writes a series' corrected layer into a tag of its own on
the series' source. The tag comes from the target's mapping, never from a default:
`tags[series id]` when the map has it, else the series' external id with the suffix. A tag
that is the external id of a series of that source must never be written; `reads_from` is
that comparison, and the publishing service calls it when a target is saved and again
immediately before every write.

Comparison is by a normal form, so that two spellings of one point are one point:

- PI: without regard to case, and `\\SERVER\TAG` on the source's data server is the bare
  `TAG`. Only PI points are written; an AF attribute is a reference whose point cannot be
  told from its path, so it is no tag (`well_formed` refuses it).
  Against the series of the workspace's *other* PI sources only the tag name counts, whatever
  the server: two sources may be one archive.
- OPC UA: `ns=<index>;<i|s|g|b>=<identifier>` with the namespace index written out. Against
  the series of other OPC UA sources only the identifier counts, in every namespace. A node id
  that names its namespace by URI (`nsu=`) or another server (`srv=`) cannot be compared by
  index and is no tag; a *series* read through such an id is compared by its identifier alone,
  in every namespace.

No database and no network here.
"""

from __future__ import annotations

import base64
import unicodedata
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from asyncua import ua
from asyncua.ua.uaerrors import UaError

PI = "pi_web_api"
OPC_UA = "opc_ua"
HISTORIAN_TYPES = (PI, OPC_UA)
MAX_SUFFIX = 64
MAX_TAGS = 5000
MAX_TAG = 1000
MAX_NAMESPACE = 0xFFFF
MAX_NUMERIC = 0xFFFFFFFF
KEYS = frozenset({"source_id", "suffix", "tags"})
_LETTERS = {
    ua.NodeIdType.TwoByte: "i",
    ua.NodeIdType.FourByte: "i",
    ua.NodeIdType.Numeric: "i",
    ua.NodeIdType.String: "s",
    ua.NodeIdType.Guid: "g",
    ua.NodeIdType.ByteString: "b",
}


class ConfigError(ValueError):
    """A historian target's config that is refused; `code` is the 422's detail."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _control(text: str) -> bool:
    return any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in text)


def validate_shape(config: object) -> dict[str, Any]:
    """A historian target's config as stored, checked for its shape only: `source_id` a UUID,
    `suffix` 1 to 64 characters without control characters, `tags` a map of at most 5 000
    series ids (UUIDs) to tags of 1 to 1000 characters, and at least one of the two.

    The ids are returned in their canonical form. Whether the source and the series exist,
    and whether a tag is one a series is read from, is the service's to check.

    Raises:
        ConfigError: `invalid_config` (not a map, or a key it does not have),
            `unknown_source`, `invalid_suffix`, `invalid_tags`, `no_mapping`.
    """
    if not isinstance(config, Mapping) or not set(config) <= KEYS:
        raise ConfigError("invalid_config")
    try:
        source_id = str(uuid.UUID(config.get("source_id")))
    except (ValueError, TypeError, AttributeError):
        raise ConfigError("unknown_source") from None
    stored: dict[str, Any] = {"source_id": source_id}
    suffix = config.get("suffix")
    if suffix is not None:
        if not isinstance(suffix, str) or not 1 <= len(suffix) <= MAX_SUFFIX or _control(suffix):
            raise ConfigError("invalid_suffix")
        stored["suffix"] = suffix
    tags = config.get("tags")
    if tags is not None:
        if not isinstance(tags, Mapping) or len(tags) > MAX_TAGS:
            raise ConfigError("invalid_tags")
        kept: dict[str, str] = {}
        for series_id, tag in tags.items():
            try:
                key = str(uuid.UUID(series_id))
            except (ValueError, TypeError, AttributeError):
                raise ConfigError("invalid_tags") from None
            if not isinstance(tag, str) or not 1 <= len(tag.strip()) <= MAX_TAG or _control(tag):
                raise ConfigError("invalid_tags")
            if key in kept:
                raise ConfigError("invalid_tags")
            kept[key] = tag.strip()
        if kept:
            stored["tags"] = kept
    if "suffix" not in stored and "tags" not in stored:
        raise ConfigError("no_mapping")
    return stored


def _node(text: str) -> ua.NodeId | None:
    try:
        return ua.NodeId.from_string(text)
    except (UaError, ValueError):
        return None


def _local_node(text: str) -> ua.NodeId | None:
    """A node id of the server's own namespaces that can be sent: a namespace index that fits
    a UInt16 and, for a numeric id, an identifier that fits a UInt32. asyncua parses values
    outside these ranges and fails only when it encodes them."""
    node = _node(text)
    if node is None or isinstance(node, ua.ExpandedNodeId) or node.NodeIdType not in _LETTERS:
        return None
    if not 0 <= node.NamespaceIndex <= MAX_NAMESPACE:
        return None
    if _LETTERS[node.NodeIdType] == "i" and (
        not isinstance(node.Identifier, int) or not 0 <= node.Identifier <= MAX_NUMERIC
    ):
        return None
    return node


def _identifier(node: ua.NodeId) -> str:
    """`<letter>=<identifier>` of a node id, the same text for every spelling of one identifier."""
    letter = _LETTERS[node.NodeIdType]
    value = node.Identifier
    if isinstance(value, bytes):
        text = base64.b64encode(value).decode()
    else:
        text = str(value).lower() if isinstance(value, uuid.UUID) else str(value)
    return f"{letter}={text}"


def _data_server(source_config: Mapping[str, Any]) -> str:
    return str(source_config.get("data_server", "")).casefold()


def _pi_point(tag: str, data_server: str) -> str | None:
    r"""The normal form of a PI point path: `tag` for a point of `data_server` (bare or with the
    server), `\\other\tag` for one of another server; None for anything that is no PI point."""
    text = tag.strip().casefold()
    if not text or "|" in text or "/" in text:
        return None
    if not text.startswith("\\\\"):
        return None if "\\" in text else text
    server, _, name = text[2:].partition("\\")
    if not server or not name or "\\" in name:
        return None
    return name if f"\\\\{server}" == data_server else f"\\\\{server}\\{name}"


def normal_form(type_: str, source_config: Mapping[str, Any], tag: str) -> str | None:
    """The normal form of a tag a target of `type_` may write on the source, or None when it is
    none (see the module's rules). Two tags with one normal form are one point."""
    if type_ == PI:
        return _pi_point(tag, _data_server(source_config))
    node = _local_node(tag.strip())
    return None if node is None else f"ns={node.NamespaceIndex};{_identifier(node)}"


def well_formed(type_: str, source_config: Mapping[str, Any], tag: str) -> bool:
    """Whether `tag` is a tag a target of `type_` may name at all."""
    return normal_form(type_, source_config, tag) is not None


def _suffixed(type_: str, external_id: str, suffix: str) -> str | None:
    """A series' external id with the suffix: appended to a PI point path, or to the identifier
    of a string node id; None where there is no such form."""
    if type_ == PI:
        return f"{external_id}{suffix}"
    node = _local_node(external_id)
    if node is None or node.NodeIdType != ua.NodeIdType.String:
        return None
    return f"ns={node.NamespaceIndex};s={node.Identifier!s}{suffix}"


def resolve(
    type_: str,
    source_config: Mapping[str, Any],
    config: Mapping[str, Any],
    series_id: uuid.UUID,
    external_id: str,
) -> str | None:
    """The tag a target with `config` writes the series to: `tags[series id]` when the map has
    it, else its external id with the suffix; None when the mapping gives it none (no entry and
    no suffix, a node id without a suffix form, or a result that is no tag)."""
    tags = config.get("tags")
    tag = tags.get(str(series_id)) if isinstance(tags, Mapping) else None
    if not isinstance(tag, str):
        suffix = config.get("suffix")
        tag = _suffixed(type_, external_id, suffix) if isinstance(suffix, str) and suffix else None
    if tag is None or not well_formed(type_, source_config, tag):
        return None
    return tag


def _raw(type_: str, text: str) -> str:
    return text.strip().casefold() if type_ == PI else text.strip()


def _read_forms(
    type_: str, source_config: Mapping[str, Any], external_id: str
) -> tuple[str | None, str | None]:
    """How a series' external id is compared: its normal form, and (OPC UA, for an id that has
    none because it names a namespace by URI or another server) its identifier alone."""
    form = normal_form(type_, source_config, external_id)
    if form is not None or type_ == PI:
        return form, None
    node = _node(external_id)
    if node is None or node.NodeIdType not in _LETTERS:
        return None, None
    return None, _identifier(node)


def _loose(type_: str, text: str) -> str | None:
    """What a tag or an external id is compared by across two sources, which may or may not
    reach the same historian under different names: a PI point's tag name without its server
    and without regard to case, an OPC UA node's identifier without its namespace (indexes are
    each server's own). None for what has no such form (an AF attribute, no node id)."""
    if type_ == PI:
        point = _pi_point(text, "")
        return None if point is None else point.rsplit("\\", 1)[-1]
    node = _node(text.strip())
    return None if node is None or node.NodeIdType not in _LETTERS else _identifier(node)


def lock_identity(type_: str, tag: str) -> str:
    """What names a tag for the lock under which publications write it one after the other:
    the identity the guard compares by across sources (`_loose`), so that two targets on two
    sources of the type that name one point take one lock, whatever server name or namespace
    index each spells it with. The tag's own text, trimmed and in lower case, for what has
    no such form: a lock too many only makes two writes wait for each other."""
    loose = _loose(type_, tag)
    return loose if loose is not None else tag.strip().lower()


def reads_from(
    type_: str,
    source_config: Mapping[str, Any],
    tag: str,
    external_ids: Iterable[str],
    elsewhere: Iterable[str] = (),
) -> bool:
    """Whether writing `tag` through the source would write a point that is read:
    one of `external_ids` (the series of that source), or one of `elsewhere` (the series of
    the workspace's other sources of the type). A tag that has no normal form is answered
    True: it is not written.

    Within the source the normal forms are compared, and the texts themselves too (for PI
    without regard to case), so an external id that has no normal form is still never equal
    to a tag. Against another source the comparison is `_loose`: two sources can be one
    historian under two addresses, so a like-named tag there counts as the same point. That
    refuses a tag of the same name on a historian that really is another one; the admin
    picks another suffix.
    """
    form = normal_form(type_, source_config, tag)
    if form is None:
        return True
    loose = _loose(type_, tag)
    if any(_loose(type_, external_id) == loose for external_id in elsewhere):
        return True
    raw = _raw(type_, tag)
    any_namespace = form.split(";", 1)[1] if type_ == OPC_UA else None
    for external_id in external_ids:
        if _raw(type_, external_id) == raw:
            return True
        read, identifier = _read_forms(type_, source_config, external_id)
        if read == form or (identifier is not None and identifier == any_namespace):
            return True
    return False
