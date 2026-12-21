import hashlib
import json
import math
from datetime import datetime, timezone

FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
          "output_tokens", "reasoning_output_tokens", "total_tokens")


def timestamp(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        result = float(value)
    else:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        if datetime.fromisoformat(str(value).replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("timestamp must include a timezone")
    if not math.isfinite(result):
        raise ValueError("timestamp must be finite")
    return result


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def normalize_usage(value):
    if not isinstance(value, dict):
        raise ValueError("usage must be an object")
    result = {}
    for k in FIELDS:
        n = value.get(k)
        if n is not None and (not isinstance(n, int) or isinstance(n, bool) or n < 0):
            raise ValueError("invalid token count: " + k)
        result[k] = n
    if all(result[k] is not None for k in ("input_tokens", "output_tokens")):
        total = result["input_tokens"] + result["output_tokens"]
        if result["total_tokens"] is None:
            result["total_tokens"] = total
        elif total != result["total_tokens"]:
            raise ValueError("total_tokens != input_tokens + output_tokens")
    for child, parent in [("cached_input_tokens", "input_tokens"),
                          ("reasoning_output_tokens", "output_tokens")]:
        if result[child] is not None and result[parent] is not None and result[child] > result[parent]:
            raise ValueError(child + " exceeds " + parent)
    if result["total_tokens"] is None:
        raise ValueError("usage has no total")
    return result


def sums(rows):
    rows = list(rows)
    result = {k: sum(r[k] or 0 for r in rows) for k in FIELDS}
    result["unknown_fields"] = [k for k in FIELDS if any(r[k] is None for r in rows)]
    result["cache_hit_percent"] = (100 * result["cached_input_tokens"] / result["input_tokens"]
        if result["input_tokens"] and not any(k in result["unknown_fields"]
            for k in ("input_tokens", "cached_input_tokens")) else None)
    return result
