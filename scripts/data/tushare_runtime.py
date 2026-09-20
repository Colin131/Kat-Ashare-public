#!/usr/bin/env python3
"""Controlled Tushare transport policy for KAT-Ashare.

Tushare 1.4.x creates requests sessions internally and inherits proxy
environment variables.  This module provides one narrow policy shared by the
dashboard, Python workers, and reusable research clients:

* normal and user-configured proxies are inherited;
* the confirmed loopback discard proxy 127.0.0.1:9 always fails closed;
* exact-host direct transport is available only through an explicit operator
  policy outside a network-disabled Codex sandbox;
* an explicit inherit/direct policy remains available for operators;
* token values are never logged or persisted here.
"""
from __future__ import annotations

from contextlib import contextmanager
import ipaddress
import os
import threading
from typing import Any, Callable
from urllib.parse import urlsplit


POLICY_ENV = "KAT_TUSHARE_PROXY_POLICY"
POLICY_AUTO = "auto"
POLICY_INHERIT = "inherit"
POLICY_DIRECT = "direct"
VALID_POLICIES = {POLICY_AUTO, POLICY_INHERIT, POLICY_DIRECT}

TUSHARE_DIRECT_HOSTS = (
    "api.waditu.com",
    "api.tushare.pro",
)
_PROXY_ENV_NAMES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
_NO_PROXY_ENV_NAMES = ("NO_PROXY", "no_proxy")
_CONFIRMED_DISCARD_PORTS = {9}
_ENV_LOCK = threading.RLock()


class TushareProxyPolicyError(RuntimeError):
    """Raised when a Tushare request would violate the transport policy."""


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _proxy_endpoint(value: str | None) -> tuple[str | None, int | None]:
    raw = str(value or "").strip()
    if not raw:
        return None, None
    parsed = urlsplit(raw if "://" in raw else f"//{raw}")
    try:
        port = parsed.port
    except ValueError:
        return parsed.hostname, None
    return parsed.hostname, port


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_confirmed_discard_proxy(value: str | None) -> bool:
    host, port = _proxy_endpoint(value)
    return _is_loopback(host) and port in _CONFIRMED_DISCARD_PORTS


def configured_policy() -> str:
    policy = str(os.environ.get(POLICY_ENV, POLICY_AUTO)).strip().lower()
    if policy not in VALID_POLICIES:
        allowed = ", ".join(sorted(VALID_POLICIES))
        raise TushareProxyPolicyError(
            f"invalid {POLICY_ENV}={policy!r}; expected one of: {allowed}"
        )
    return policy


def proxy_diagnostics() -> dict[str, Any]:
    """Return token-free, credential-free transport diagnostics."""
    raw_policy = str(os.environ.get(POLICY_ENV, POLICY_AUTO)).strip().lower()
    endpoints = []
    proxy_names = {name.upper() for name in _PROXY_ENV_NAMES}
    for name, value in os.environ.items():
        if name.upper() not in proxy_names:
            continue
        host, port = _proxy_endpoint(value)
        endpoints.append(
            {
                "name": name,
                "host": host,
                "port": port,
                "confirmed_discard": _is_confirmed_discard_proxy(value),
            }
        )
    return {
        "policy": raw_policy,
        "policy_valid": raw_policy in VALID_POLICIES,
        "codex_sandbox_network_disabled": _truthy(
            os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED")
        ),
        "proxy_endpoints": endpoints,
        "exact_direct_hosts": list(TUSHARE_DIRECT_HOSTS),
    }


def _effective_proxy_for_scheme(scheme: str) -> str | None:
    return (
        os.environ.get(f"{scheme}_proxy")
        or os.environ.get(f"{scheme.upper()}_PROXY")
        or os.environ.get("all_proxy")
        or os.environ.get("ALL_PROXY")
    )


def _should_use_exact_direct_hosts(schemes: tuple[str, ...]) -> bool:
    policy = configured_policy()
    if policy == POLICY_INHERIT:
        return False
    sandbox_network_disabled = _truthy(
        os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED")
    )
    if policy == POLICY_DIRECT:
        if sandbox_network_disabled:
            raise TushareProxyPolicyError(
                "refusing direct Tushare transport inside a network-disabled Codex sandbox; "
                "use an explicitly approved outside-sandbox read-only command"
            )
        return True
    effective_proxies = [
        value
        for value in (_effective_proxy_for_scheme(scheme) for scheme in schemes)
        if value
    ]
    discard_proxies = [
        value for value in effective_proxies if _is_confirmed_discard_proxy(value)
    ]
    if discard_proxies:
        raise TushareProxyPolicyError(
            "Tushare is routed to the Codex network-disable proxy 127.0.0.1:9; "
            "auto policy fails closed and will not bypass that boundary"
        )
    return False


@contextmanager
def tushare_network_scope(*, schemes: tuple[str, ...] = ("http", "https")):
    """Apply the selected policy for one Tushare SDK call, then restore env."""
    use_direct_hosts = _should_use_exact_direct_hosts(schemes)
    if not use_direct_hosts:
        yield
        return

    with _ENV_LOCK:
        previous = {
            name: (name in os.environ, os.environ.get(name))
            for name in _NO_PROXY_ENV_NAMES
        }
        existing: list[str] = []
        for name in _NO_PROXY_ENV_NAMES:
            existing.extend(
                item.strip()
                for item in os.environ.get(name, "").split(",")
                if item.strip()
            )
        merged: list[str] = []
        seen: set[str] = set()
        for item in existing + list(TUSHARE_DIRECT_HOSTS):
            key = item.lower()
            if key not in seen:
                merged.append(item)
                seen.add(key)
        value = ",".join(merged)
        for name in _NO_PROXY_ENV_NAMES:
            os.environ[name] = value
        try:
            yield
        finally:
            for name, (existed, old_value) in previous.items():
                if existed:
                    os.environ[name] = old_value or ""
                else:
                    os.environ.pop(name, None)


class ControlledProClient:
    """Proxy a Tushare DataApi and scope every endpoint call."""

    def __init__(self, raw_client: Any):
        self._raw_client = raw_client

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._raw_client, name)
        if not callable(attribute):
            return attribute

        def controlled_call(*args: Any, **kwargs: Any) -> Any:
            with tushare_network_scope(schemes=("http",)):
                return attribute(*args, **kwargs)

        controlled_call.__name__ = name
        return controlled_call


def create_pro_client(
    token: str,
    *,
    timeout: int = 30,
    pro_factory: Callable[..., Any] | None = None,
) -> ControlledProClient:
    """Create a controlled Pro client without persisting or exposing token."""
    if not token:
        raise RuntimeError("TUSHARE_TOKEN is not set")
    if pro_factory is None:
        try:
            import tushare as ts
        except ImportError as exc:  # pragma: no cover - dependency contract
            raise RuntimeError("tushare package is not installed") from exc
        pro_factory = ts.pro_api
    raw_client = pro_factory(token, timeout=timeout)
    return ControlledProClient(raw_client)
