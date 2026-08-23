from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from app.config import ProxyInstance, Settings
from app.repository import AccountHealthResult


class HealthRepositoryProtocol(Protocol):
    def get_account_health_config(self): ...

    def record_account_health_checks(self, results: list[AccountHealthResult]) -> list[int]: ...


@dataclass(frozen=True, slots=True)
class AccountInfo:
    name: str
    index: str
    source: str | None
    raw: Any


class AccountHealthChecker:
    def __init__(
        self,
        settings: Settings,
        repository: HealthRepositoryProtocol,
        *,
        instance: ProxyInstance | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.instance = instance or settings.proxy_instances()[0]

    def _base_url(self) -> str:
        if self.instance.management_base_url:
            return self.instance.management_base_url.rstrip("/")
        return f"http://{self.instance.host}:{self.instance.port}"

    def _request_json(
        self,
        path: str,
        timeout_seconds: int,
        *,
        method: str = "GET",
        body: dict[str, Any] | None = None,
    ) -> tuple[Any, int]:
        url = f"{self._base_url()}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.instance.management_key}",
                "X-Management-Key": self.instance.management_key,
                "Accept": "application/json",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
            data=data,
            method=method,
        )
        started = time.perf_counter()
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            body = response.read().decode("utf-8")
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return json.loads(body), elapsed_ms

    @staticmethod
    def _items(payload: Any) -> list[Any]:
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in ("auth_files", "authFiles", "files", "accounts", "items", "data"):
                value = payload.get(key)
                if isinstance(value, list):
                    return value
        return []

    @staticmethod
    def _account_from_item(item: Any, index: int) -> AccountInfo:
        if isinstance(item, dict):
            raw_index = item.get(
                "auth_index",
                item.get("auth-index", item.get("index", item.get("id", index))),
            )
            account_index = str(raw_index).strip() if raw_index is not None else str(index)
            if not account_index:
                account_index = str(index)
            source = item.get("source") or item.get("type") or item.get("provider")
            name = (
                item.get("name")
                or item.get("account_name")
                or item.get("email")
                or item.get("file")
                or item.get("path")
                or source
                or f"account-{account_index}"
            )
            return AccountInfo(str(name), account_index, str(source) if source else None, item)
        return AccountInfo(str(item), str(index), None, item)

    @staticmethod
    def _status_from_error(error: Exception) -> str:
        if isinstance(error, TimeoutError):
            return "timeout"
        if isinstance(error, urllib.error.HTTPError):
            if error.code in (401, 403):
                return "auth_failed"
            if error.code == 429:
                return "rate_limited"
        return "error"

    @staticmethod
    def _status_from_account(account: AccountInfo) -> tuple[str, str | None]:
        if not isinstance(account.raw, dict):
            return "healthy", None

        raw_status = str(account.raw.get("status") or "").strip().lower()
        status_message = account.raw.get("status_message")
        message = str(status_message).strip() if status_message else None

        combined = " ".join(
            str(value) for value in (raw_status, message, account.raw.get("error")) if value
        ).lower()
        if account.raw.get("disabled") is True or "account disabled" in combined:
            return "disabled", message or "account disabled"
        if any(term in combined for term in ("expired", "invalid token", "token expired", "unauthorized", "forbidden")):
            return "expired", message or raw_status or "account expired or credentials invalid"
        if any(term in combined for term in ("usage_limit_reached", "usage limit", "quota exceeded", "quota exhausted")):
            return "quota_exhausted", message or raw_status or "usage limit reached"
        if account.raw.get("unavailable") is True:
            return "error", message or raw_status or "account unavailable"
        if account.raw.get("failed") is True:
            return "error", message or raw_status or "account failed"
        if raw_status in {"healthy", "ok", "success", "available", "enabled", "active"}:
            return "healthy", message
        if raw_status in {"timeout"}:
            return "timeout", message
        if raw_status in {"auth_failed", "unauthorized", "forbidden"}:
            return "expired", message or "credentials invalid"
        if raw_status in {"rate_limited", "rate-limit", "limited"}:
            return "rate_limited", message
        if raw_status:
            return "error", message or raw_status
        return "healthy", message

    @staticmethod
    def _value_by_keys(payload: Any, keys: set[str]) -> Any:
        if not isinstance(payload, dict):
            return None
        normalized = {key.lower().replace("-", "_"): value for key, value in payload.items()}
        for key in keys:
            if key in normalized:
                return normalized[key]
        for value in payload.values():
            result = AccountHealthChecker._value_by_keys(value, keys)
            if result is not None:
                return result
        return None

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        if isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc)
        if not isinstance(value, str) or not value.strip():
            return None
        text = value.strip()
        try:
            if text.isdigit():
                return datetime.fromtimestamp(int(text), tz=timezone.utc)
            return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            return None

    @classmethod
    def _timing_from_account(
        cls, account: AccountInfo, checked_at: datetime
    ) -> tuple[datetime | None, datetime | None]:
        reset_seconds = cls._value_by_keys(
            account.raw,
            {"x_codex_primary_reset_after_seconds", "codex_primary_reset_after_seconds", "primary_reset_after_seconds"},
        )
        if isinstance(reset_seconds, list) and reset_seconds:
            reset_seconds = reset_seconds[0]
        try:
            reset_at = checked_at + timedelta(seconds=int(reset_seconds))
        except (TypeError, ValueError):
            reset_at = None
        expires_at = cls._parse_datetime(
            cls._value_by_keys(account.raw, {"expires_at", "expiry", "expiration", "expired_at", "expires"})
        )
        return reset_at, expires_at

    @staticmethod
    def _redact(value: Any) -> Any:
        secret_keys = {
            "api-key", "api_key", "access_token", "refresh_token", "id_token",
            "authorization", "token", "secret", "password",
        }
        if isinstance(value, dict):
            return {
                key: "***" if key.lower().replace("-", "_") in secret_keys else AccountHealthChecker._redact(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [AccountHealthChecker._redact(item) for item in value]
        return value

    @staticmethod
    def _list_value(payload: Any, key: str) -> list[dict[str, Any]]:
        if not isinstance(payload, dict):
            return []
        value = payload.get(key)
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

    def _configured_api_accounts(
        self, timeout_seconds: int
    ) -> tuple[list[AccountInfo], list[AccountHealthResult]]:
        accounts: list[AccountInfo] = []
        failures: list[AccountHealthResult] = []
        checked_at = datetime.now(timezone.utc)
        for endpoint, kind in (
            ("/v0/management/codex-api-key", "第三方 Codex API"),
            ("/v0/management/openai-compatibility", "第三方 OpenAI 兼容 API"),
        ):
            try:
                payload, _ = self._request_json(endpoint, timeout_seconds)
            except Exception as error:
                failures.append(AccountHealthResult(
                    instance_id=self.instance.id,
                    account_name=kind,
                    account_index=f"{kind}:config",
                    source="configured-api",
                    status=self._status_from_error(error),
                    latency_ms=None,
                    error_message=f"读取配置失败：{self._safe_error(error)}",
                    checked_at=checked_at,
                    raw_json="{}",
                ))
                continue

            if endpoint.endswith("codex-api-key"):
                for position, entry in enumerate(self._list_value(payload, "codex-api-key"), 1):
                    auth_index = str(entry.get("auth-index") or "").strip()
                    base_url = str(entry.get("base-url") or "").strip()
                    raw = {
                        "configured_api": True,
                        "base_url": base_url,
                        "disabled": False,
                        "kind": kind,
                    }
                    accounts.append(AccountInfo(
                        f"{kind} #{position}", auth_index or f"codex-config-{position}",
                        kind, raw,
                    ))
                continue

            for provider in self._list_value(payload, "openai-compatibility"):
                name = str(provider.get("name") or "未命名").strip()
                base_url = str(provider.get("base-url") or "").strip()
                disabled = provider.get("disabled") is True
                entries = self._list_value(provider, "api-key-entries") or [provider]
                for position, entry in enumerate(entries, 1):
                    auth_index = str(entry.get("auth-index") or provider.get("auth-index") or "").strip()
                    raw = {
                        "configured_api": True,
                        "base_url": base_url,
                        "disabled": disabled,
                        "kind": kind,
                    }
                    suffix = f" #{position}" if len(entries) > 1 else ""
                    accounts.append(AccountInfo(
                        f"{kind} · {name}{suffix}",
                        auth_index or f"compat-config-{name}-{position}", kind, raw,
                    ))
        return accounts, failures

    def _check_configured_api(
        self, account: AccountInfo, timeout_seconds: int
    ) -> tuple[str, str | None, int | None]:
        raw = account.raw if isinstance(account.raw, dict) else {}
        if raw.get("disabled") is True:
            return "disabled", "配置已停用", None
        base_url = str(raw.get("base_url") or "").rstrip("/")
        if not base_url or account.index.startswith(("codex-config-", "compat-config-")):
            return "error", "配置缺少可用的账号索引或上游地址", None
        try:
            response, latency_ms = self._request_json(
                "/v0/management/api-call",
                timeout_seconds,
                method="POST",
                body={
                    "auth_index": account.index,
                    "method": "GET",
                    "url": f"{base_url}/models",
                    "header": {"Authorization": "Bearer $TOKEN$", "Accept": "application/json"},
                },
            )
        except Exception as error:
            return self._status_from_error(error), self._safe_error(error), None
        upstream_status = response.get("status_code") if isinstance(response, dict) else None
        if isinstance(upstream_status, int) and 200 <= upstream_status < 300:
            return "healthy", f"上游 API 正常（HTTP {upstream_status}）", latency_ms
        if upstream_status in (401, 403):
            return "expired", f"上游 API 认证失败（HTTP {upstream_status}）", latency_ms
        if upstream_status == 429:
            return "rate_limited", "上游 API 请求受限（HTTP 429）", latency_ms
        return "error", f"上游 API 返回 HTTP {upstream_status or '未知'}", latency_ms

    def _safe_error(self, error: Exception) -> str:
        message = str(error) or error.__class__.__name__
        secret = self.instance.management_key
        if secret:
            message = message.replace(secret, "***")
        return message[:1000]

    def check_now(self, *, timeout_seconds: int | None = None) -> list[AccountHealthResult]:
        checked_at = datetime.now(timezone.utc)
        timeout_value = timeout_seconds or self.repository.get_account_health_config().timeout_seconds
        try:
            payload, latency_ms = self._request_json(
                "/v0/management/auth-files", timeout_value
            )
        except Exception as error:
            result = AccountHealthResult(
                instance_id=self.instance.id,
                account_name="CLIProxyAPI 管理接口",
                account_index="0",
                source=None,
                status=self._status_from_error(error),
                latency_ms=None,
                error_message=self._safe_error(error),
                checked_at=checked_at,
                raw_json="{}",
            )
            self.repository.record_account_health_checks([result])
            return [result]

        accounts = [
            self._account_from_item(item, index)
            for index, item in enumerate(self._items(payload))
        ]
        if not accounts:
            accounts = [AccountInfo("CLIProxyAPI 管理接口", "0", None, payload)]
        configured_accounts, config_failures = self._configured_api_accounts(timeout_value)
        results = list(config_failures)
        accounts.extend(configured_accounts)
        for account in accounts:
            if isinstance(account.raw, dict) and account.raw.get("configured_api"):
                status, error_message, account_latency = self._check_configured_api(
                    account, timeout_value
                )
            else:
                status, error_message = self._status_from_account(account)
                account_latency = latency_ms
            reset_at, expires_at = self._timing_from_account(account, checked_at)
            results.append(AccountHealthResult(
                instance_id=self.instance.id,
                account_name=account.name,
                account_index=account.index,
                source=account.source,
                status=status,
                latency_ms=account_latency,
                error_message=error_message,
                checked_at=checked_at,
                raw_json=json.dumps(self._redact(account.raw), ensure_ascii=False)[:10000],
                reset_at=reset_at,
                expires_at=expires_at,
            ))
        self.repository.record_account_health_checks(results)
        return results


class AccountHealthCheckerGroup:
    def __init__(
        self,
        repository: HealthRepositoryProtocol,
        checkers: list[AccountHealthChecker],
    ) -> None:
        self.repository = repository
        self.checkers = checkers

    def check_now(
        self, *, timeout_seconds: int | None = None
    ) -> list[AccountHealthResult]:
        results: list[AccountHealthResult] = []
        for checker in self.checkers:
            results.extend(checker.check_now(timeout_seconds=timeout_seconds))
        return results
