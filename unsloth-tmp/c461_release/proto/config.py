"""Node config validation (ROADMAP item A2).

Onboarding is deliberately trivial — "one config file plus a tokenizer from
the registry" — which also makes the config file the entire input surface of
a node's identity. This module turns that file into validated, typed data
before anything touches the registry or the hub:

    from proto.config import load_node_config, ConfigError

    cfg = load_node_config("config/node.example.json")
    cfg.node_id, cfg.family, cfg.tokenizer    # validated strings
    cfg.tokenizer_path                        # resolved against the config file

The schema is tiny and closed:

    {
      "node_id":   "<string>",   # required
      "family":    "<string>",   # required — registry family name
      "tokenizer": "<path>"      # required — relative to the config file;
                               #   a name that is not on disk selects the
                               #   tokenizer BUNDLED in the package (no clone)
    }

Every deviation raises ``ConfigError`` (a ``ValueError``): missing file,
unreadable/undecodable file, invalid JSON, non-object top level, missing
required keys, wrong value types, or unknown keys. All problems found in a
single pass are reported together, so an operator fixes the file once
instead of rediscovering one error per run.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

#: The complete set of allowed keys — the schema is closed (unknown keys fail).
REQUIRED_KEYS = ("node_id", "family", "tokenizer")


class ConfigError(ValueError):
    """A node config file is missing, unreadable, or violates the schema."""


@dataclass(frozen=True)
class NodeConfig:
    """Validated node config (ROADMAP A2).

    ``config_path`` is the (resolved) file the config was loaded from;
    ``tokenizer_path`` resolves ``tokenizer`` against that file's directory
    unless it is already absolute. The dataclass is frozen: validation is
    the only mutation a config ever sees.

    A ``tokenizer`` value that does not exist on disk is NOT a validation
    error: it is the bundle marker (owner directive OD-ALLINONE-01 item 2.1).
    ``Node.join`` materialises the shipped tokenizer for ``family`` in that
    case, so an installed wheel joins with no repo clone and no download.
    Validation stays type/shape-only, exactly as before.
    """

    node_id: str
    family: str
    tokenizer: str
    config_path: Path

    @property
    def tokenizer_path(self) -> Path:
        """Tokenizer path resolved relative to the config file (or absolute)."""
        p = Path(self.tokenizer)
        return p if p.is_absolute() else self.config_path.parent / p


def load_node_config(path) -> NodeConfig:
    """Load and validate a node config file.

    Raises ``ConfigError`` on any schema violation, with every problem found
    in one pass listed in the message.
    """
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"config {config_path}: file not found")
    try:
        raw = config_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"config {config_path}: unreadable ({e})") from e
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ConfigError(
            f"config {config_path}: invalid JSON (line {e.lineno}, column "
            f"{e.colno}): {e.msg}"
        ) from e
    if not isinstance(data, dict):
        raise ConfigError(
            f"config {config_path}: top-level JSON value must be an object, "
            f"got {type(data).__name__}"
        )

    problems = []
    missing = [k for k in REQUIRED_KEYS if k not in data]
    for k in missing:
        problems.append(f"missing required key {k!r}")
    for k in REQUIRED_KEYS:
        if k in data and not isinstance(data[k], str):
            problems.append(
                f"key {k!r} must be a string, got {type(data[k]).__name__}"
            )
    unknown = sorted(set(data) - set(REQUIRED_KEYS))
    if unknown:
        problems.append(
            "unknown key(s) "
            + ", ".join(repr(k) for k in unknown)
            + " (allowed: "
            + ", ".join(repr(k) for k in REQUIRED_KEYS)
            + ")"
        )
    if problems:
        raise ConfigError(f"config {config_path}: " + "; ".join(problems))

    return NodeConfig(
        node_id=data["node_id"],
        family=data["family"],
        tokenizer=data["tokenizer"],
        config_path=config_path.resolve(),
    )
