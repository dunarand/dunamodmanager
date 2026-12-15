"""Resource limits shared by staged metadata readers."""

import os
import re
import stat
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_FOMOD_CONFIG_BYTES = 8 * 1024 * 1024
MAX_XML_NODES = 200_000
MAX_METADATA_DEPTH = 64

_JSON_PUNCTUATION = re.compile(r'["{}\[\],:]')
_JSON_STRING_TAIL = re.compile(r'[^"\\]*+(?:\\[\s\S][^"\\]*+)*+"')


class MetadataLimitError(ValueError):
    """Staged metadata exceeds a parsing budget."""


def read_bounded_metadata(path: Path, max_bytes: int) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
        status = os.fstat(source.fileno())
        if not stat.S_ISREG(status.st_mode):
            raise ValueError(f"Metadata must be a regular file: {path}")
        if status.st_size > max_bytes:
            raise MetadataLimitError(f"Metadata exceeds size limit: {path}")
        data = source.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise MetadataLimitError(f"Metadata exceeds size limit: {path}")
    return data


class _BoundedTreeBuilder(ET.TreeBuilder):
    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.nodes = 0

    def start(self, tag: str, attrs: dict[str, str]) -> ET.Element:
        self.depth += 1
        self.nodes += 1 + len(attrs)
        if self.nodes > MAX_XML_NODES or self.depth > MAX_METADATA_DEPTH:
            raise MetadataLimitError("XML metadata exceeds structure limit")
        return super().start(tag, attrs)

    def end(self, tag: str) -> ET.Element:
        self.depth -= 1
        return super().end(tag)

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise MetadataLimitError("Document type declarations are unsupported in staged metadata")


def parse_bounded_xml(data: bytes | str) -> ET.Element:
    return ET.fromstring(data, parser=ET.XMLParser(target=_BoundedTreeBuilder()))


def check_json_structure(content: str, max_tokens: int) -> int:
    depth = 0
    index = 0
    position = 0
    while match := _JSON_PUNCTUATION.search(content, position):
        index += 1
        if index > max_tokens:
            raise MetadataLimitError("JSON metadata exceeds structure limit")
        token = content[match.start()]
        position = match.end()
        if token == '"':
            # Anchor at the opening quote so malformed strings are scanned once.
            end = _JSON_STRING_TAIL.match(content, position)
            if end is None:
                raise ValueError("Unterminated JSON metadata string")
            position = end.end()
        elif token in ("{", "["):
            depth += 1
            if depth > MAX_METADATA_DEPTH:
                raise MetadataLimitError("JSON metadata exceeds nesting limit")
        elif token in ("}", "]"):
            depth -= 1
    return index
