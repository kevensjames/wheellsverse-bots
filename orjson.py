"""Safe stand-in for the `orjson` package, built on Python's own `json`.

Why this file exists
--------------------
orjson 3.13.0 and older have five published memory-safety and parsing flaws
(CVE-2026-111182, -111186, -111189, -120505, -120506) and no official fix.
Nothing in this repo asks for orjson, but chromadb installs it, and discord.py,
curl_cffi (used by yfinance) and duckduckgo_search switch to it on their own
whenever it is installed. chromadb cannot start without a module of this name.

This file sits in the app root, which comes before site-packages on the import
path (PYTHONPATH=/app in the Dockerfile), so those libraries load it instead.
The Dockerfile also uninstalls the real package.

It covers what those libraries call. An option it does not support raises an
error instead of quietly writing something different.

Delete this file, and the two Dockerfile lines that go with it, once chromadb
no longer needs orjson or orjson ships a fixed release.
"""
from __future__ import annotations

import dataclasses
import datetime
import enum
import json
import math
import sys
import uuid
from typing import Any, Callable, Optional, Union

__version__ = "0.0.0+wheellsverse.stdlib"

OPT_INDENT_2 = 1 << 0
OPT_NAIVE_UTC = 1 << 1
OPT_NON_STR_KEYS = 1 << 2
OPT_OMIT_MICROSECONDS = 1 << 3
OPT_SERIALIZE_NUMPY = 1 << 4
OPT_SORT_KEYS = 1 << 5
OPT_STRICT_INTEGER = 1 << 6
OPT_UTC_Z = 1 << 7
OPT_PASSTHROUGH_SUBCLASS = 1 << 8
OPT_PASSTHROUGH_DATETIME = 1 << 9
OPT_APPEND_NEWLINE = 1 << 10
OPT_PASSTHROUGH_DATACLASS = 1 << 11
OPT_SERIALIZE_DATACLASS = 0
OPT_SERIALIZE_UUID = 0

_SUPPORTED = (OPT_INDENT_2 | OPT_NON_STR_KEYS | OPT_SERIALIZE_NUMPY
              | OPT_SORT_KEYS | OPT_APPEND_NEWLINE)
_MAX_DEPTH = 254  # the same nesting limit orjson.dumps has

JSONEncodeError = TypeError


class JSONDecodeError(json.JSONDecodeError):
    """Raised by loads() for anything that is not valid JSON."""


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


def loads(obj: Union[bytes, bytearray, memoryview, str], /) -> Any:
    """Parse JSON from UTF-8 bytes or a str."""
    if isinstance(obj, (bytes, bytearray, memoryview)):
        try:
            text = bytes(obj).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise JSONDecodeError("input is not valid UTF-8", "", 0) from exc
    elif isinstance(obj, str):
        text = obj
    else:
        raise JSONDecodeError("Input must be bytes, bytearray, memoryview, or str", "", 0)
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise JSONDecodeError(exc.msg, exc.doc, exc.pos) from None
    except (ValueError, RecursionError) as exc:
        raise JSONDecodeError(str(exc) or "invalid JSON", text, 0) from None


def _key(key: Any, option: int) -> str:
    if isinstance(key, str) and not isinstance(key, enum.Enum):
        return str.__str__(key)
    if not option & OPT_NON_STR_KEYS:
        raise JSONEncodeError("Dict key must be str")
    if isinstance(key, enum.Enum):
        return _key(key.value, option)
    if key is None:
        return "null"
    if isinstance(key, bool):
        return "true" if key else "false"
    if isinstance(key, int):
        return int.__repr__(key)
    if isinstance(key, float):
        return float.__repr__(key) if math.isfinite(key) else "null"
    if isinstance(key, (datetime.datetime, datetime.date, datetime.time)):
        return key.isoformat()
    if isinstance(key, uuid.UUID):
        return str(key)
    raise JSONEncodeError(f"Dict key type is not supported: {type(key).__name__}")


def _plain(obj: Any, default: Optional[Callable[[Any], Any]], option: int, depth: int) -> Any:
    """Turn obj into plain dict/list/str/int/float/bool/None, the way orjson reads it."""
    if obj is None or obj is True or obj is False:
        return obj
    if depth > _MAX_DEPTH:
        raise JSONEncodeError("Recursion limit reached")
    if isinstance(obj, enum.Enum):
        return _plain(obj.value, default, option, depth + 1)
    if isinstance(obj, (str, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {_key(k, option): _plain(v, default, option, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v, default, option, depth + 1) for v in obj]
    if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
        return obj.isoformat()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _plain(getattr(obj, f.name), default, option, depth + 1)
                for f in dataclasses.fields(obj) if not f.name.startswith("_")}
    if option & OPT_SERIALIZE_NUMPY and type(obj).__module__.split(".")[0] == "numpy" \
            and hasattr(obj, "tolist"):
        return _plain(obj.tolist(), default, option, depth + 1)
    if default is not None:
        return _plain(default(obj), default, option, depth + 1)
    raise JSONEncodeError(f"Type is not JSON serializable: {type(obj).__name__}")


def dumps(obj: Any, /, default: Optional[Callable[[Any], Any]] = None,
          option: Optional[int] = None) -> bytes:
    """Write JSON as UTF-8 bytes, compact unless OPT_INDENT_2 is given."""
    option = option or 0
    if option & ~_SUPPORTED:
        raise JSONEncodeError("this orjson stand-in does not support that option")
    try:
        text = json.dumps(
            _plain(obj, default, option, 0),
            ensure_ascii=False,
            allow_nan=False,
            check_circular=False,
            indent=2 if option & OPT_INDENT_2 else None,
            separators=(",", ": ") if option & OPT_INDENT_2 else (",", ":"),
            sort_keys=bool(option & OPT_SORT_KEYS),
        )
        out = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise JSONEncodeError("str is not valid UTF-8: surrogates not allowed") from exc
    return out + b"\n" if option & OPT_APPEND_NEWLINE else out


# frozendict's optional C build patches `orjson.orjson`, the real package's inner module.
orjson = sys.modules[__name__]
