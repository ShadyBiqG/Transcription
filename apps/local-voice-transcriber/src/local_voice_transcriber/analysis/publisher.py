"""Immutable atomic artifacts with digest verification and escaped HTML."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
from pathlib import Path
from uuid import uuid4

from .models import AnalysisConflictError, canonical_json


def render_html(result: dict) -> str:
    parts = [
        "<!doctype html><html lang='ru'><meta charset='utf-8'>",
        "<title>AI-анализ встречи</title><body><h1>AI-анализ встречи</h1>",
        "<p>Черновик. Важные выводы требуют проверки по исходным цитатам.</p>",
    ]
    for category, title in (
        ("summary", "Резюме"),
        ("topics", "Темы"),
        ("decisions", "Решения"),
        ("action_items", "Поручения"),
        ("open_questions", "Открытые вопросы"),
        ("key_moments", "Ключевые моменты"),
    ):
        parts.append("<h2>" + title + "</h2>")
        items = [result[category]] if category == "summary" else result[category]
        for item in items:
            parts.append(
                "<article><p>" + html.escape(item.get("text", item.get("description", ""))) + "</p>"
            )
            if category == "action_items":
                parts.append(
                    "<p>Ответственный: "
                    + html.escape(
                        item.get("assignee_text") or item.get("assignee_group_id") or "не указан"
                    )
                    + "; срок: "
                    + html.escape(item.get("due_text") or "не указан")
                    + "</p>"
                )
            if "status" in item:
                parts.append("<p>Статус: " + html.escape(item["status"]) + "</p>")
            for evidence in item["evidence"]:
                parts.append(
                    "<blockquote>"
                    + html.escape(evidence["quote"])
                    + "<small> ["
                    + html.escape(evidence["source_segment_id"])
                    + "]</small></blockquote>"
                )
            parts.append("</article>")
    for warning in result["warnings"]:
        parts.append("<p>" + html.escape(warning) + "</p>")
    return "".join(parts) + "</body></html>"


class AnalysisPublisher:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        # UUID-scoped immutable publications can exceed MAX_PATH on Windows.
        # Normalize the root once so traversal checks and relative manifests use
        # the same namespace; never expose the native prefix in public paths.
        if os.name == "nt" and not str(self.root).startswith("\\\\?\\"):
            value = str(self.root)
            self.root = Path(
                "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\")
                else "\\\\?\\" + value
            )

    def _path(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise AnalysisConflictError("Некорректный путь артефакта анализа")
        return path

    def publish(self, run: dict, snapshot: dict, result: dict) -> dict:
        if any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", run[key]) for key in ("job_id", "id")):
            raise AnalysisConflictError("Некорректный идентификатор артефакта")
        # A timed-out old IO thread must never overwrite a newer attempt's committed files.
        publication_id = uuid4().hex
        relative = run["job_id"] + "/" + run["id"] + "/" + publication_id
        directory = self._path(relative)
        directory.mkdir(parents=True, exist_ok=True)
        files = {}
        contents = {
            "input.json": canonical_json(snapshot),
            "result.json": canonical_json(result),
            "result.html": render_html(result),
        }
        for name, text in contents.items():
            path = self._path(relative + "/" + name)
            data = text.encode("utf-8")
            temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
            try:
                with temporary.open("wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            files[name] = {
                "path": str(path.relative_to(self.root)),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        manifest = {
            "publication_id": publication_id,
            "files": files,
            "snapshot_hash": run["snapshot_hash"],
            "profile_hash": run["profile_hash"],
        }
        target = self._path(relative + "/manifest.json")
        temporary = target.with_suffix("." + uuid4().hex + ".tmp")
        try:
            temporary.write_text(canonical_json(manifest), encoding="utf-8")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        # Verify the same bytes that readers will consume before database publication.
        self.read(manifest, "result.json")
        self.read(manifest, "result.html")
        return manifest

    def read(self, manifest: dict, filename: str) -> bytes:
        try:
            record = manifest["files"][filename]
            body = self._path(record["path"]).read_bytes()
            if hashlib.sha256(body).hexdigest() != record["sha256"]:
                raise AnalysisConflictError("Повреждён опубликованный артефакт анализа")
            return body
        except (KeyError, OSError, ValueError) as error:
            raise AnalysisConflictError("Артефакт анализа недоступен") from error

    def load_result(self, manifest: dict) -> dict:
        try:
            return json.loads(self.read(manifest, "result.json").decode("utf-8"))
        except (ValueError, UnicodeError) as error:
            raise AnalysisConflictError("Артефакт анализа повреждён") from error
