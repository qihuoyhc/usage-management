from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from threading import RLock
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class ErrorLogFile:
    name: str
    size_bytes: int
    modified_at: datetime
    category: str
    method: str | None
    url: str | None
    api_key: str | None
    status: int | None
    error_type: str | None
    message: str | None


_ERROR_MESSAGE_RE = re.compile(
    r'"error"\s*:\s*\{.*?"message"\s*:\s*"((?:\\.|[^"\\])*)"',
    re.DOTALL,
)
_MESSAGE_RE = re.compile(r'"message"\s*:\s*"((?:\\.|[^"\\])*)"', re.DOTALL)
_ERROR_STRING_RE = re.compile(r'"error"\s*:\s*"((?:\\.|[^"\\])*)"', re.DOTALL)
_ERROR_TYPE_RE = re.compile(
    r'"error"\s*:\s*\{.*?"type"\s*:\s*"((?:\\.|[^"\\])*)"',
    re.DOTALL,
)
_STATUS_RE = re.compile(r"^Status:\s*(\d{3})\s*$", re.MULTILINE | re.IGNORECASE)
_METHOD_RE = re.compile(r"^Method:\s*([^\r\n]+)$", re.MULTILINE | re.IGNORECASE)
_URL_RE = re.compile(r"^URL:\s*([^\r\n]+)$", re.MULTILINE | re.IGNORECASE)
_AUTHORIZATION_RE = re.compile(
    r"^Authorization:\s*Bearer\s+([^\s\r\n]+)",
    re.MULTILINE | re.IGNORECASE,
)
_SUMMARY_HEAD_BYTES = 32 * 1024
_SUMMARY_TAIL_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class ErrorLogSummary:
    method: str | None
    url: str | None
    api_key: str | None
    status: int | None
    error_type: str | None
    message: str | None


def extract_error_message(content: str) -> str | None:
    matches = (
        _ERROR_MESSAGE_RE.findall(content)
        or _ERROR_STRING_RE.findall(content)
        or _MESSAGE_RE.findall(content)
    )
    if not matches:
        return None
    encoded = matches[-1]
    try:
        message = json.loads(f'"{encoded}"')
    except json.JSONDecodeError:
        message = encoded
    normalized = re.sub(r"\s+", " ", str(message)).strip()
    return normalized or None


def _extract_json_string(matches: list[str]) -> str | None:
    if not matches:
        return None
    encoded = matches[-1]
    try:
        value = json.loads(f'"{encoded}"')
    except json.JSONDecodeError:
        value = encoded
    normalized = re.sub(r"\s+", " ", str(value)).strip()
    return normalized or None


def extract_error_type(content: str) -> str | None:
    return _extract_json_string(_ERROR_TYPE_RE.findall(content))


def mask_api_key(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        return ""
    if "..." in normalized or "…" in normalized:
        return normalized
    if len(normalized) <= 8:
        return "*" * len(normalized)
    prefix_length = 4 if normalized.lower().startswith("sk-") else 3
    return f"{normalized[:prefix_length]}...{normalized[-4:]}"


def extract_error_log_summary(content: str) -> ErrorLogSummary:
    method_matches = _METHOD_RE.findall(content)
    url_matches = _URL_RE.findall(content)
    authorization_matches = _AUTHORIZATION_RE.findall(content)
    status_matches = _STATUS_RE.findall(content)
    return ErrorLogSummary(
        method=method_matches[0].strip() if method_matches else None,
        url=url_matches[0].strip() if url_matches else None,
        api_key=(mask_api_key(authorization_matches[0]) if authorization_matches else None),
        status=int(status_matches[-1]) if status_matches else None,
        error_type=extract_error_type(content),
        message=extract_error_message(content),
    )


class ErrorLogReader:
    def __init__(self, log_directory: str | Path) -> None:
        self.log_directory = Path(log_directory).expanduser()
        self._summary_cache: dict[str, tuple[int, int, ErrorLogSummary]] = {}
        self._files_cache: tuple[ErrorLogFile, ...] | None = None
        self._cache_lock = RLock()

    @property
    def available(self) -> bool:
        return self.log_directory.is_dir()

    def list_files(self) -> list[ErrorLogFile]:
        with self._cache_lock:
            cached = self._files_cache
        if cached is not None:
            return list(cached)
        return self.refresh()

    def refresh(self) -> list[ErrorLogFile]:
        if not self.available:
            with self._cache_lock:
                self._files_cache = ()
            return []
        items: list[ErrorLogFile] = []
        visible_names: set[str] = set()
        for path in self.log_directory.iterdir():
            if (
                not path.is_file()
                or path.suffix.lower() != ".log"
                or not path.name.startswith("error-")
            ):
                continue
            try:
                stat = path.stat()
                summary = self._summary_for(path, stat.st_size, stat.st_mtime_ns)
            except OSError:
                continue
            visible_names.add(path.name)
            items.append(
                ErrorLogFile(
                    name=path.name,
                    size_bytes=stat.st_size,
                    modified_at=datetime.fromtimestamp(stat.st_mtime, timezone.utc),
                    category="请求错误",
                    method=summary.method,
                    url=summary.url,
                    api_key=summary.api_key,
                    status=summary.status,
                    error_type=summary.error_type,
                    message=summary.message,
                )
            )
        with self._cache_lock:
            for stale_name in set(self._summary_cache) - visible_names:
                self._summary_cache.pop(stale_name, None)
            self._files_cache = tuple(
                sorted(items, key=lambda item: item.modified_at, reverse=True)
            )
            return list(self._files_cache)

    def _summary_for(self, path: Path, size: int, modified_ns: int) -> ErrorLogSummary:
        with self._cache_lock:
            cached = self._summary_cache.get(path.name)
            if cached and cached[:2] == (size, modified_ns):
                return cached[2]
        with path.open("rb") as handle:
            head = handle.read(_SUMMARY_HEAD_BYTES)
            handle.seek(max(size - _SUMMARY_TAIL_BYTES, 0))
            tail = handle.read()
        content = (head + b"\n" + tail).decode("utf-8", errors="replace")
        summary = extract_error_log_summary(content)
        with self._cache_lock:
            self._summary_cache[path.name] = (size, modified_ns, summary)
        return summary

    def count_for_date(self, day: date, timezone_: ZoneInfo) -> int:
        return sum(
            1
            for item in self.list_files()
            if item.modified_at.astimezone(timezone_).date() == day
        )

    def resolve_file(self, name: str) -> Path | None:
        if not self.available or not name or Path(name).name != name:
            return None
        candidate = (self.log_directory / name).resolve()
        try:
            candidate.relative_to(self.log_directory.resolve())
        except ValueError:
            return None
        if (
            not candidate.is_file()
            or candidate.suffix.lower() != ".log"
            or not candidate.name.startswith("error-")
        ):
            return None
        return candidate

    def read_file(self, name: str) -> str | None:
        candidate = self.resolve_file(name)
        if candidate is None:
            return None
        return candidate.read_text(encoding="utf-8", errors="replace")
