import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

class Blocked(ValueError):
    def __init__(self, reason, detail):
        self.reason = reason
        super().__init__(detail)

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)

def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()

def filehash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def now():
    return datetime.now(timezone.utc).isoformat()

def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False)+'\n')

def require(condition, reason, detail):
    if not condition:
        raise Blocked(reason, detail)
