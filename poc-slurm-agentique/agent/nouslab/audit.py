"""Journal d'audit chaîné : chaque appel d'outil est tracé et non répudiable.

Chaque entrée contient le hash de la précédente. `verify()` rejoue la chaîne et
détecte toute suppression ou réécriture — indispensable dès qu'un agent a le
droit de drainer un nœud ou d'annuler un job.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import time


class AuditLog:
    def __init__(self, path: str | pathlib.Path | None = None):
        self.path = pathlib.Path(path) if path else None
        self.entries: list[dict] = []
        self._prev = "0" * 16
        if self.path and self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self.entries.append(json.loads(line))
            if self.entries:
                self._prev = self.entries[-1]["hash"]

    def append(self, **fields) -> dict:
        entry = {
            "seq": len(self.entries) + 1,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "prev": self._prev,
            **fields,
        }
        entry["hash"] = hashlib.sha256(
            json.dumps({k: v for k, v in entry.items() if k != "hash"},
                       sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()[:16]
        self._prev = entry["hash"]
        self.entries.append(entry)
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def verify(self) -> dict:
        prev = "0" * 16
        for i, e in enumerate(self.entries, start=1):
            body = {k: v for k, v in e.items() if k != "hash"}
            expect = hashlib.sha256(
                json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()[:16]
            if e.get("prev") != prev or e.get("hash") != expect or e.get("seq") != i:
                return {"valid": False, "broken_at": i}
            prev = e["hash"]
        return {"valid": True, "entries": len(self.entries), "head": prev}

    def actions(self) -> list[dict]:
        return [e for e in self.entries if e.get("mutating")]
