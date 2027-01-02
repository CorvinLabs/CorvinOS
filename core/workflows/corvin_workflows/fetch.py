"""The ``fetch`` step: read public web data without a model.

HTTPS GET only, and only to hosts the operator allowed (deny by default). The L35 egress policy is asked too, so a
``forbidden_hosts`` entry always wins. Every address a host resolves to must be public, the connection goes to the
address that was checked, and every redirect is judged like a new request.
"""
from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlsplit

_REPO = Path(__file__).resolve().parents[3]

MAX_ITEMS = 600
MAX_BODY = 3 * 1024 * 1024
MAX_TOTAL = 40 * 1024 * 1024
MAX_HOSTS = 100
_TIMEOUT_S = 20          # one socket read
_REQUEST_DEADLINE_S = 60  # one request, however slowly it trickles
_STEP_DEADLINE_S = 600
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_WORKERS = 6
_REDIRECTS = 3
_FAILED_RATIO = 0.2
_USER_AGENT = "corvin-workflow-fetch/1.0"
_HOST = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_PLACEHOLDER = re.compile(r"\{(item|input\.[A-Za-z_][A-Za-z0-9_]*)\}")


class FetchRefused(RuntimeError):
    """The request is not allowed. Retrying cannot change that."""

    final_failure = True


# ── the operator's allowlist ────────────────────────────────────────────────


def normalise_host(host: str) -> str:
    """A public DNS name, or ValueError. IP addresses, ``localhost`` and single labels are not names to allow."""
    name = str(host).strip().lower().rstrip(".")
    if not _HOST.match(name) or name.endswith((".local", ".internal", ".localhost")):
        raise ValueError(f"not a public host name: {str(host)[:80]!r}")
    return name


def _hosts_file(tenant_id: str) -> Path:
    forge_dir = _REPO / "corvin_operator" / "forge"
    if str(forge_dir) not in sys.path:
        sys.path.insert(0, str(forge_dir))
    from forge import paths as forge_paths  # noqa: PLC0415

    return forge_paths.tenant_global_dir(tenant_id) / "workflows" / "fetch_hosts.json"


def allowed_hosts(tenant_id: str) -> list[str]:
    try:
        raw = json.loads(_hosts_file(tenant_id).read_text(encoding="utf-8"))
        return sorted({normalise_host(h) for h in raw})
    except (OSError, ValueError, TypeError):
        return []  # missing or damaged: nothing is allowed


def save_allowed_hosts(tenant_id: str, hosts: list[str]) -> list[str]:
    clean = sorted({normalise_host(h) for h in hosts})
    if len(clean) > MAX_HOSTS:
        raise ValueError(f"at most {MAX_HOSTS} hosts")
    path = _hosts_file(tenant_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="fetch_hosts.")  # mkstemp creates 0600
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(clean, fh)
    os.replace(tmp, path)
    return clean


def _egress_allows(host: str, tenant_id: str) -> bool:
    shared = _REPO / "corvin_operator" / "bridges" / "shared"
    if str(shared) not in sys.path:
        sys.path.insert(0, str(shared))
    from egress_gate import load_egress_gate_for_tenant  # noqa: PLC0415 - a missing gate refuses the step

    gate = load_egress_gate_for_tenant(tenant_id)
    return gate is None or gate.validate(host, channel="workflow-fetch").allowed


# ── one request ─────────────────────────────────────────────────────────────


def url_host(template: str) -> str:
    """The host of a URL template. It must be written out: no placeholder may pick where a request goes."""
    parts = urlsplit(str(template))
    if parts.scheme != "https" or "{" in parts.netloc or "@" in parts.netloc or parts.port not in (None, 443):
        raise ValueError("url must be https://<host>/... with the host written out")
    return normalise_host(parts.hostname or "")


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        if ip in _NAT64:  # the gateway would connect to the IPv4 address inside
            ip = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        elif ip.is_site_local:
            return False
    return ip.is_global


def _public_address(host: str) -> str:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = [info[4][0] for info in infos]
    if not addresses or not all(is_public(a) for a in addresses):
        raise FetchRefused(f"{host} does not resolve to a public address")
    return addresses[0]


class _Pinned(http.client.HTTPSConnection):
    """Connects to the address that was checked, with the certificate checked against the name."""

    def __init__(self, host: str, address: str) -> None:
        super().__init__(host, 443, timeout=_TIMEOUT_S, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._address, 443), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _get_once(url: str, address: str) -> tuple[int, dict[str, str], bytes]:
    parts = urlsplit(url)
    conn = _Pinned(parts.hostname or "", address)

    def cut() -> None:
        if conn.sock is not None:
            with contextlib.suppress(OSError):
                conn.sock.shutdown(socket.SHUT_RDWR)

    # A per-read timeout never ends a host that sends one byte every 19 seconds (headers included).
    watchdog = threading.Timer(_REQUEST_DEADLINE_S, cut)
    watchdog.daemon = True
    watchdog.start()
    started = time.monotonic()
    try:
        conn.request("GET", (parts.path or "/") + (f"?{parts.query}" if parts.query else ""),
                     headers={"User-Agent": _USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"})
        res = conn.getresponse()
        body = res.read(MAX_BODY + 1)
        if time.monotonic() - started >= _REQUEST_DEADLINE_S:
            raise TimeoutError(f"no complete answer within {_REQUEST_DEADLINE_S} s")
        return res.status, {k.lower(): v for k, v in res.getheaders()}, body
    finally:
        watchdog.cancel()
        conn.close()


def get(url: str, check: Callable[[str], str]) -> bytes:
    """The body of ``url``. ``check(url)`` returns the address to connect to or raises FetchRefused."""
    for _hop in range(_REDIRECTS + 1):
        for attempt in (1, 2, 3):
            status, headers, body = _get_once(url, check(url))
            if status not in (429, 500, 502, 503, 504) or attempt == 3:
                break
            time.sleep(attempt * 2)
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            url = urljoin(url, headers["location"])
            continue
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        if len(body) > MAX_BODY:
            raise RuntimeError(f"the answer is larger than {MAX_BODY // 1024 // 1024} MB")
        return body
    raise RuntimeError("too many redirects")


# ── the step ────────────────────────────────────────────────────────────────


def build_url(template: str, item: Any, inputs: dict[str, Any]) -> str:
    def value(match: re.Match[str]) -> str:
        key = match.group(1)
        raw = item if key == "item" else inputs.get(key[6:])
        text = "" if raw is None else str(raw)
        if text in ("", ".", "..") or len(text) > 200 or isinstance(raw, (dict, list)):
            raise ValueError(f"{{{key}}} has no usable value")
        return quote(text, safe="")

    return _PLACEHOLDER.sub(value, template)


def pick(data: Any, path: str) -> Any:
    for part in path.split("."):
        if isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        elif isinstance(data, dict):
            data = data.get(part)
        else:
            return None
    return data


def _parse(body: bytes, node: dict[str, Any]) -> dict[str, Any]:
    if node.get("format", "json") == "text":
        return {"text": body.decode("utf-8", "replace")}
    data = json.loads(body.decode("utf-8", "replace"))
    select = node.get("select")
    if not select:
        return {"data": data}
    out = {name: pick(data, path) for name, path in select.items()}
    if all(v is None for v in out.values()):
        raise RuntimeError("none of the 'select' paths exists in the answer")
    return out


def validate_fetch(node: dict[str, Any]) -> None:
    url = node.get("url")
    if not isinstance(url, str) or not url:
        raise ValueError("fetch step requires 'url'")
    url_host(url)
    rest = _PLACEHOLDER.sub("", url)
    if "{" in rest or "}" in rest:
        raise ValueError("url placeholders are {item} and {input.<name>}")
    if "{item}" in url and not isinstance(node.get("items_from"), str):
        raise ValueError("'{item}' needs 'items_from'")
    if node.get("format", "json") not in ("json", "text"):
        raise ValueError("'format' is json or text")
    select = node.get("select")
    if select is not None:
        if node.get("format", "json") != "json" or not isinstance(select, dict) or not select or not all(
                isinstance(k, str) and k.isidentifier() and isinstance(v, str) for k, v in select.items()):
            raise ValueError("'select' maps field names to dotted paths of a json answer")


def execute_fetch(*, node, engine, state, inputs, audit) -> dict[str, Any]:
    from .code_exec import _resolve_selector  # noqa: PLC0415

    tenant = str(state.get("__tenant_id__") or "_default")
    template = node["url"]
    host = url_host(template)
    allowed = set(allowed_hosts(tenant))
    verdicts: dict[str, str] = {}

    def check(url: str) -> str:
        try:
            name = url_host(url)
        except ValueError as exc:
            raise FetchRefused(f"refused address: {exc}") from exc
        if name not in allowed:
            raise FetchRefused(f"the host {name} is not allowed: allow it under Ready, Web access, then run again")
        if name not in verdicts:
            if not _egress_allows(name, tenant):
                raise FetchRefused(f"the network policy of this installation forbids {name}")
            verdicts[name] = _public_address(name)
        return verdicts[name]

    check(template.replace("{", "").replace("}", ""))  # refuse before the first request, not per item
    batch = isinstance(node.get("items_from"), str)
    items: list[Any] = [None]
    if batch:
        items = _resolve_selector(node["items_from"], state=state, inputs=inputs)
        if not isinstance(items, list) or not items:
            raise ValueError(f"fetch: items_from {node['items_from']!r} is not a list with entries")
        if len(items) > MAX_ITEMS:
            raise ValueError(f"fetch: {len(items)} items are more than {MAX_ITEMS}")
    total = [0]
    deadline = time.monotonic() + _STEP_DEADLINE_S
    cancel = state.get("__cancel__")

    def one(item: Any) -> tuple[Any, dict[str, Any] | None, str]:
        if cancel is not None and cancel.is_set():
            return item, None, "stopped"
        if time.monotonic() > deadline:
            return item, None, f"the step ran out of its {_STEP_DEADLINE_S} s"
        try:
            body = get(build_url(template, item, inputs), check)
            total[0] += len(body)
            if total[0] > MAX_TOTAL:
                raise FetchRefused(f"the step read more than {MAX_TOTAL // 1024 // 1024} MB; use 'select' or fewer items")
            return item, _parse(body, node), ""
        except FetchRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - one broken item is reported, not fatal
            return item, None, f"{type(exc).__name__}: {str(exc)[:120]}"

    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        results = list(pool.map(one, items))
    failed = [(item, why) for item, data, why in results if data is None]
    audit("node.fetch", node_id=node["id"], host=host, requests=len(items), failed=len(failed), bytes=total[0])
    if len(failed) > len(items) * _FAILED_RATIO:
        raise RuntimeError(f"{len(failed)} of {len(items)} requests to {host} failed, e.g. {failed[0][1]}")
    # ``fetched`` marks bulk data: a model prompt gets an excerpt, code steps get everything.
    if not batch:
        return {"fetched": True, **results[0][1]}
    rows = [{"item": item, **data} for item, data, _why in results if data is not None]
    return {"fetched": True, "rows": rows, "count": len(rows), "failed": [item for item, _why in failed]}
