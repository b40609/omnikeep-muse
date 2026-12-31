"""One UTF-8 JSON operation on stdin. Only 'detail' emits private content."""

import json
import sqlite3
import sys
from contextlib import closing

from .net import Failure
from .store import connect, detail, enrich, provide, save


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(2_000_001)
        if len(raw) > 2_000_000:
            raise Failure("invalid_request")
        request = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(request, dict) or not all(isinstance(v, str) for v in request.values()):
            raise Failure("invalid_request")
        op = request.pop("op", "")
        with closing(connect()) as db:
            if op == "save":
                result = {"item_id": save(db, **request), "saved": True, "level": "L0", "content_rev": 1, "cover": None}
            elif op in ("enrich", "provide", "detail"):
                result = {"enrich": enrich, "provide": provide, "detail": detail}[op](db, **request)
            else:
                raise Failure("invalid_operation")
        sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode())
        return 0
    except Failure as exc:
        code = exc.code
    except (ValueError, TypeError, RecursionError):
        code = "invalid_request"
    except (sqlite3.Error, OSError):
        code = "storage_error"
    print(json.dumps({"error": code}))
    return 1


if __name__ == "__main__":
    sys.exit(main())
