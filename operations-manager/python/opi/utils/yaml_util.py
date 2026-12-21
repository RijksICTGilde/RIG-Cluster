"""Loading, querying and updating YAML files, with JSONPath for the queries.

The only place in ``opi`` that builds a YAML parser or emitter. Each profile below is a
pair of functions, and a caller picks the pair that matches its file:

- project files: round-trip, quotes preserved, a multi-line value as a | block
- a file that is read and written back: ``load_yaml_round_trip`` plus one of the
  ``dump_yaml_for_go`` writers, which Helm, kustomize and kubectl read
- read-only parsing: ``load_yaml_safe`` and ``load_yaml_documents_safe``
- text whose scalars must stay as written: ``load_yaml_untyped``
"""

import functools
import logging
import os
import tempfile
from io import StringIO
from typing import TYPE_CHECKING, Any

from jsonpath_ng.exceptions import JSONPathError
from jsonpath_ng.ext import parse as jsonpath_parse
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.representer import RoundTripRepresenter
from ruamel.yaml.scalarstring import DoubleQuotedScalarString, SingleQuotedScalarString

if TYPE_CHECKING:
    from jsonpath_ng import JSONPath

logger = logging.getLogger(__name__)

#: Wide enough that the emitter never breaks a scalar across lines.
_NO_FOLDING_WIDTH = 10**9


@functools.lru_cache(maxsize=4096)
def compiled_jsonpath(path: str) -> JSONPath:
    """A compiled jsonpath expression, shared across all callers.

    ``jsonpath_ng.ext.parse`` rebuilds the ply parser on every call (7.4 ms against 0.026 ms
    for the ``find()`` after it), and the refresh path parses dozens of them per deployment.
    Only the EXPRESSION is cached, never data or results: the key is the path string alone
    and the nodes of jsonpath_ng set their attributes in ``__init__`` only, so sharing them
    between projects and tasks is safe. Do not hand the expression to code that sets
    attributes on it.
    """
    return jsonpath_parse(path)


def _fits_literal_block(data: str) -> bool:
    """Whether a string should be written as a literal block scalar.

    A carriage return disqualifies it: a block scalar writes the ``\\r`` out raw and
    YAML normalizes line breaks on read, so ``a\\r\\nb`` would come back as ``a\\nb``.
    Quoting escapes it and the value survives the round-trip.
    """
    return "\n" in data and "\r" not in data


def _represent_multiline_str(representer: Any, data: str) -> Any:  # noqa: ANN401  # a ruamel representer
    """Emit a multi-line string as a literal block (``|``), not a quoted one-liner.

    AGE-encrypted values (realm passwords, api keys, user-env-vars, attachments)
    are wrapped in ``LiteralScalarString`` where they are produced, but that ruamel
    type does not survive a round-trip through JSON, which the modal-edit wizard
    session does. The value then reached the dumper as a plain ``str`` and came out
    as one unreadable line full of ``\\n`` escapes. Choosing the style here, in the
    one canonical writer, makes it hold for every write path instead of asking each
    of them to remember.
    """
    return representer.represent_scalar("tag:yaml.org,2002:str", data, style="|" if _fits_literal_block(data) else None)


_QUOTED_REPRESENTERS = {
    SingleQuotedScalarString: RoundTripRepresenter.represent_single_quoted_scalarstring,
    DoubleQuotedScalarString: RoundTripRepresenter.represent_double_quoted_scalarstring,
}


def _represent_quoted_scalarstring(representer: Any, data: str) -> Any:  # noqa: ANN401  # a ruamel representer
    """Same rule for a scalar the loader read back as quoted.

    ``preserve_quotes`` keeps the quoting of values that were already quoted, which is
    what we want for single-line ones. A multi-line quoted scalar, though, is only ever
    the damage described above, already committed; re-emitting it verbatim would leave
    such a file broken forever. Rewriting it as a block repairs it on the next write.
    """
    if _fits_literal_block(data):
        return representer.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return _QUOTED_REPRESENTERS[type(data)](representer, data)


def _create_yaml_writer() -> YAML:
    """Create a consistently configured YAML writer for project files."""
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.default_flow_style = False
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.representer.ignore_aliases = lambda *_: True
    # Registration is by exact type, so LiteralScalarString and the other ruamel
    # scalar-string subclasses keep their own representers and are unaffected.
    yaml.representer.add_representer(str, _represent_multiline_str)
    for quoted_type in _QUOTED_REPRESENTERS:
        yaml.representer.add_representer(quoted_type, _represent_quoted_scalarstring)
    return yaml


def _create_yaml_loader() -> YAML:
    """Create the round-trip loader that matches the project-file writer."""
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    return yaml


def _create_plain_yaml() -> YAML:
    """Create ruamel's unconfigured round-trip parser and emitter.

    Round-trip, so a scalar keeps the source form it was written in: the safe loader
    resolves ``0755`` to 755, and go-yaml then reads a different value than the file had.

    Helm, kustomize and kubectl parse YAML 1.1, where ``on`` and ``0755`` are a bool and
    an octal int; ruamel emits 1.2, where they are strings and stay unquoted. A value that
    reads differently on the two sides is a known gap, not something this profile fixes.
    """
    return YAML()


def _create_safe_loader() -> YAML:
    """Create the loader for read-only parsing: no custom tags, no round-trip types."""
    return YAML(typ="safe")


def _create_untyped_loader() -> YAML:
    """Create the loader that leaves every scalar as the text it was written as."""
    # The base loader builds no Python objects, only str, list and dict.
    return YAML(typ="base")  # nosemgrep: python.lang.security.deserialization.avoid-unsafe-ruamel.avoid-unsafe-ruamel


def load_yaml_from_path(file_path: str) -> dict[str, Any] | None:
    """The parsed YAML, or None when the file is missing or does not parse."""
    try:
        if not os.path.exists(file_path):
            logger.error(f"YAML file not found: {file_path}")
            return None

        yaml = _create_yaml_loader()

        with open(file_path, encoding="utf-8") as f:
            data = yaml.load(f)

        return data

    except Exception as e:
        logger.exception(f"Error loading YAML file {file_path}: {e}")
        return None


def save_yaml_to_path(file_path: str, data: dict[str, Any]) -> bool:
    """Save YAML data to a file path, atomically.

    The dump goes to a temporary file in the same directory and is then moved into place
    with os.replace, which is atomic on a single filesystem. A reader therefore sees either
    the old file or the complete new one, never a half-written one.

    This matters because the previous implementation opened the target with mode "w", which
    truncates first: a dump that raised partway (an unrepresentable value reaching the
    dumper) left a truncated or empty file behind, which a subsequent commit would then
    happily publish. Callers also ignored the False return, so that damage was silent.

    Raises:
        OSError, ValueError: propagated from the dump or the move. Deliberately raised
            rather than returned as False, so a failed write can never be mistaken for a
            successful one by a caller that does not check the return value.
    """
    yaml = _create_yaml_writer()

    dir_name = os.path.dirname(file_path)
    if dir_name:
        os.makedirs(dir_name, exist_ok=True)

    # Same directory as the target, so os.replace stays within one filesystem.
    fd, tmp_path = tempfile.mkstemp(prefix=f".{os.path.basename(file_path)}.", dir=dir_name or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)
    except BaseException:
        # Leave the existing file untouched and drop the partial temporary.
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        logger.exception(f"Error saving YAML file {file_path}")
        raise

    logger.debug(f"Successfully saved YAML to: {file_path}")
    return True


def find_value_by_jsonpath(data: dict[str, Any], json_path: str, default: Any = None) -> Any:  # noqa: ANN401  # a YAML tree, any scalar or mapping
    """The value at ``json_path``, or ``default`` when the path matches nothing."""
    try:
        if not data:
            return default

        jsonpath_expr = compiled_jsonpath(json_path)
        matches = jsonpath_expr.find(data)

        return matches[0].value if matches else default

    except (JSONPathError, ValueError, TypeError, KeyError) as e:
        logger.error(f"Error querying JSONPath '{json_path}': {e}")
        return default


def load_yaml_from_string(yaml_string: str) -> dict[str, Any] | None:
    """The parsed YAML, or None when the text does not parse."""
    try:
        yaml = _create_yaml_loader()

        data = yaml.load(StringIO(yaml_string))

        return data

    except Exception as e:
        logger.exception(f"Error parsing YAML string: {e}")
        return None


def dump_yaml_to_string(data: dict[str, Any]) -> str:
    """Dump YAML data to a string through the canonical writer.

    Raises:
        Propagates any dumper error: ProjectStore commits this string straight into git,
        where an empty string would publish an empty project file.
    """
    yaml = _create_yaml_writer()

    output = StringIO()
    yaml.dump(data, output)

    return output.getvalue()


def load_yaml_documents_from_string(yaml_string: str) -> list[Any] | None:
    """Load every document of a possibly multi-document YAML string, round-trip.

    The round-trip loader is what makes the canonical writer able to keep comments and
    literal blocks: a value read back as a block scalar carries that style with it.
    A generated manifest directory contains both single- and multi-document files, so a
    reader that only understands the first document silently skips the rest.

    Returns:
        Every document in order, or None when the text does not parse.
    """
    yaml = _create_yaml_loader()

    try:
        return list(yaml.load_all(StringIO(yaml_string)))
    except YAMLError as e:
        logger.warning(f"Error parsing YAML string: {e}")
        return None


def dump_yaml_documents_to_string(documents: list[Any]) -> str:
    """Dump one or more documents back to a string through the canonical writer.

    A single document comes out without a leading ``---``, so a file that holds one
    document keeps the shape it had.

    Empty documents are dropped. The loader turns a trailing ``---`` into a ``None``
    document, and ``dump_all`` would write that back as ``--- null``, which kubectl
    rejects with ``Object 'Kind' is missing``.

    Raises:
        Propagates any dumper error, for the reason given on dump_yaml_to_string.
    """
    yaml = _create_yaml_writer()

    output = StringIO()
    yaml.dump_all([document for document in documents if document is not None], output)

    return output.getvalue()


def update_value_by_jsonpath(data: dict[str, Any], json_path: str, new_value: Any) -> bool:  # noqa: ANN401  # a YAML tree, any scalar or mapping
    """Set the value at ``json_path`` in ``data`` in place. False when the path matches nothing."""
    try:
        if not data:
            logger.error("Cannot update value in empty data")
            return False

        jsonpath_expr = compiled_jsonpath(json_path)
        matches = jsonpath_expr.find(data)

        if not matches:
            logger.error(f"JSONPath '{json_path}' not found in data")
            return False

        matches[0].full_path.update(data, new_value)

        logger.debug(f"Successfully updated JSONPath '{json_path}' to: {new_value}")
        return True

    except Exception as e:
        logger.exception(f"Error updating JSONPath '{json_path}': {e}")
        return False


def load_yaml_safe(yaml_string: str) -> Any:  # noqa: ANN401  # a YAML tree, any scalar or mapping
    """Parse YAML for reading only: a mapping of plain dicts, lists and scalars.

    Raises:
        YAMLError: when the text does not parse.
    """
    return _create_safe_loader().load(StringIO(yaml_string))


def load_yaml_untyped(yaml_string: str) -> Any:  # noqa: ANN401  # a YAML tree, any scalar or mapping
    """Parse YAML without resolving scalar types: every scalar comes back as its source text.

    ``010`` stays ``"010"`` and ``true`` stays ``"true"``, so a value survives verbatim.
    Quotes around a scalar are still consumed, and an empty value becomes an empty string.

    Raises:
        YAMLError: when the text does not parse.
    """
    return _create_untyped_loader().load(StringIO(yaml_string))


def load_yaml_documents_safe(yaml_string: str) -> list[Any]:
    """Parse every document of a possibly multi-document YAML string, for reading only.

    Raises:
        YAMLError: when the text does not parse.
    """
    return list(_create_safe_loader().load_all(StringIO(yaml_string)))


def load_yaml_round_trip(yaml_string: str) -> Any:  # noqa: ANN401  # a YAML tree, any scalar or mapping
    """Parse YAML whose result is emitted again, by one of the ``dump_yaml_for_go`` writers.

    A rewrite keeps the comments and the source form of every scalar, so a file in which
    nothing changed comes out byte-identical.

    Raises:
        YAMLError: when the text does not parse.
    """
    return _create_plain_yaml().load(StringIO(yaml_string))


def dump_yaml_for_go(data: Any) -> str:  # noqa: ANN401  # a YAML tree, any scalar or mapping
    """Dump a file that a Go consumer reads.

    Folds a scalar past the emitter's default width, which collapses runs of whitespace in
    it. Use ``dump_yaml_for_go_unfolded`` for a file whose values must survive verbatim.
    """
    output = StringIO()
    _create_plain_yaml().dump(data, output)
    return output.getvalue()


def dump_yaml_for_go_unfolded(data: Any) -> str:  # noqa: ANN401  # a YAML tree, any scalar or mapping
    """Dump a file that a Go consumer reads, keeping every scalar on one line."""
    yaml = _create_plain_yaml()
    yaml.width = _NO_FOLDING_WIDTH
    output = StringIO()
    yaml.dump(data, output)
    return output.getvalue()


def dump_yaml_double_quoted_scalar(value: str) -> str:
    """Dump a single string as a double-quoted YAML scalar, without a trailing newline.

    Escapes exactly what YAML requires and nothing else, so the value survives a
    round-trip through a manifest.
    """
    emitter = YAML(typ="safe", pure=True)
    emitter.default_style = '"'
    emitter.allow_unicode = True
    emitter.width = _NO_FOLDING_WIDTH
    output = StringIO()
    emitter.dump(value, output)
    return output.getvalue().rstrip("\n")
