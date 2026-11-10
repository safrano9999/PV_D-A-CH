"""One export worker with durable status shared by HTTP and MCP clients."""

import json
import threading
import uuid
from pathlib import Path

from osm_export import OSMExport, export_directory


class ExportJobs:
    def __init__(self):
        self._lock = threading.Lock()
        self._active = None

    def _path(self, identifier):
        if not isinstance(identifier, str) or len(identifier) != 32 or any(c not in "0123456789abcdef" for c in identifier):
            raise ValueError("invalid job id")
        folder = export_directory() / ".jobs"
        folder.mkdir(mode=0o700, exist_ok=True)
        return folder / f"{identifier}.json"

    def _write(self, identifier, record):
        path = self._path(identifier)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"job_id": identifier, **record}), encoding="utf-8")
        temporary.replace(path)

    def start(self, **parameters):
        export = OSMExport(**parameters)
        with self._lock:
            if self._active:
                raise RuntimeError("an OSM export is already running")
            identifier = uuid.uuid4().hex
            self._write(identifier, {"status": "running"})
            self._active = identifier
            threading.Thread(target=self._run, args=(identifier, export), daemon=True).start()
        return {"job_id": identifier, "status": "running"}

    def _run(self, identifier, export):
        try:
            result = export.run()
        except Exception as error:
            result = {"status": "failed", "error": str(error)[:1000]}
        finally:
            with self._lock:
                try:
                    self._write(identifier, result)
                finally:
                    self._active = None

    def status(self, identifier):
        with self._lock:
            result = json.loads(self._path(identifier).read_text(encoding="utf-8"))
            if result["status"] == "running" and identifier != self._active:
                result.update(status="failed", error="export interrupted by service restart")
            return result
