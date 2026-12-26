"""Retained content, upload, and prepared-index file layout for the handbook demo."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from projects.handbook_demo.records import PreparedIndex
from sp.records import Json


class RetainedKBFiles:
    """Read and write immutable KB domain bytes beneath one gate data directory."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def read_content(self, version_row: sqlite3.Row) -> Json:
        path = self.data_dir / version_row["content_ref"] / "content.json"
        if not path.is_file():
            if int(version_row["version"]) == 1:
                return {"documents": []}
            raise ValueError(
                f"instance version {version_row['id']} has no retained content at {path}"
            )
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(
                f"instance version {version_row['id']} has unreadable retained content at {path}"
            ) from error
        if not isinstance(state, dict) or not isinstance(state.get("documents"), list):
            raise ValueError(
                f"instance version {version_row['id']} retained content is malformed"
            )
        return state

    def read_content_digest(self, digest: str) -> Json:
        path = self.data_dir / "blobs" / f"{digest}.json"
        try:
            retained = path.read_text(encoding="utf-8")
        except OSError as error:
            raise ValueError(
                f"knowledge base content is not retained for digest {digest}"
            ) from error
        actual_digest = hashlib.sha256(retained.encode("utf-8")).hexdigest()
        if actual_digest != digest:
            raise ValueError(
                f"knowledge base content digest is corrupt: {actual_digest} != {digest}"
            )
        try:
            state = json.loads(retained)
        except json.JSONDecodeError as error:
            raise ValueError("knowledge base content bytes are corrupt") from error
        if not isinstance(state, dict) or not isinstance(state.get("documents"), list):
            raise ValueError("knowledge base content is malformed")
        return state

    def _instance_root_ref(self, instance: str) -> str:
        digest = hashlib.sha256(instance.encode("utf-8")).hexdigest()
        return f"instances/{digest}"

    def write_upload(
        self,
        *,
        instance: str,
        upload_id: str,
        filename: str,
        content: bytes,
        pages: list[Json],
        seed: str,
        dimensions: int,
    ) -> str:
        token = upload_id.rsplit("/", 1)[-1]
        reference = f"{self._instance_root_ref(instance)}/uploads/{token}"
        directory = self.data_dir / reference
        directory.mkdir(parents=True, exist_ok=False)
        (directory / "source.pdf").write_bytes(content)
        self._write_json(
            directory / "prepared.json",
            {
                "filename": filename,
                "embedding": {"seed": seed, "dimensions": dimensions},
                "pages": pages,
            },
        )
        return reference

    def read_upload(self, upload_row: sqlite3.Row) -> Json:
        path = self.data_dir / upload_row["prepared_ref"] / "prepared.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(
                f"parked upload {upload_row['id']} preparation is missing or corrupt at {path}"
            ) from error
        if not isinstance(value, dict):
            raise ValueError(
                f"parked upload {upload_row['id']} preparation is malformed at {path}"
            )
        return value

    def write_version(
        self,
        *,
        instance: str,
        kind: str,
        version_id: str,
        version: int,
        parent: str,
        state: Json,
    ) -> str:
        token = version_id.rsplit("/", 1)[-1]
        reference = (
            f"{self._instance_root_ref(instance)}/versions/{version:04d}-{token}"
        )
        directory = self.data_dir / reference
        directory.mkdir(parents=True, exist_ok=False)
        self._write_json(
            directory / "instance.json",
            {
                "instance": instance,
                "kind": kind,
                "version": version,
                "parent": parent,
            },
        )
        self._write_json(directory / "content.json", state)
        return reference

    def write_index(
        self,
        *,
        instance: str,
        name: str,
        resolution_id: str,
        instance_version: str,
        dimensions: int,
        vectors: list[Json],
    ) -> tuple[str, str]:
        preparation = {
            "name": name,
            "resolution": resolution_id,
            "instance_version": instance_version,
            "dimensions": dimensions,
            "vectors": vectors,
        }
        canonical = json.dumps(
            preparation, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        prepared_id = f"sp://prepared-index/{digest}"
        storage_ref = (
            f"{self._instance_root_ref(instance)}/indexes/{digest}/vectors.json"
        )
        path = self.data_dir / storage_ref
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if path.read_text(encoding="utf-8").rstrip("\n") != canonical:
                raise RuntimeError(f"prepared index digest collision: {prepared_id}")
        else:
            path.write_text(canonical + "\n", encoding="utf-8")
        return prepared_id, storage_ref

    def read_vectors(self, index_row: sqlite3.Row, *, index_name: str) -> list[Json]:
        path = self.data_dir / index_row["storage_ref"]
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(
                f"index {index_name!r} stored vectors are missing or corrupt at {path}"
            ) from error
        vectors = payload.get("vectors") if isinstance(payload, dict) else None
        if not isinstance(vectors, list):
            raise ValueError(
                f"index {index_name!r} stored vectors are malformed at {path}"
            )
        return vectors

    def read_prepared_index(self, instance: str, prepared: PreparedIndex) -> list[Json]:
        path = (
            self.data_dir
            / self._instance_root_ref(instance)
            / "indexes"
            / prepared.prepared_digest
            / "vectors.json"
        )
        try:
            retained = path.read_text(encoding="utf-8").rstrip("\n")
        except OSError as error:
            raise ValueError(
                f"prepared index {prepared.id} is not retained at {path}"
            ) from error
        actual_digest = hashlib.sha256(retained.encode("utf-8")).hexdigest()
        if actual_digest != prepared.prepared_digest:
            raise ValueError(
                f"prepared index {prepared.id} digest is corrupt: "
                f"{actual_digest} != {prepared.prepared_digest}"
            )
        try:
            payload = json.loads(retained)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"prepared index {prepared.id} retained bytes are corrupt"
            ) from error
        expected = {
            "name": prepared.name,
            "resolution": prepared.resolution,
            "instance_version": prepared.instance_version,
            "dimensions": prepared.dimensions,
        }
        if not isinstance(payload, dict) or any(
            payload.get(key) != value for key, value in expected.items()
        ):
            raise ValueError(
                f"prepared index {prepared.id} does not match its release composition"
            )
        vectors = payload.get("vectors")
        if not isinstance(vectors, list):
            raise ValueError(f"prepared index {prepared.id} has malformed vectors")
        return vectors

    @staticmethod
    def _write_json(path: Path, value: Json) -> None:
        canonical = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        path.write_text(canonical + "\n", encoding="utf-8")
