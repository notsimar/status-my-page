"""Pure healthcheck parsing, validation and probe helpers.

Split out of ``_healthcheck_impl.py`` (roadmap E2/R1) so the worker module
stays under the size budget. The worker imports these names into its own
namespace, keeping the single-module test/monkeypatch contract of the
``healthcheck`` compatibility shim.
"""
from __future__ import annotations

import ipaddress
import re
import subprocess
from urllib.parse import urlparse

from statuspage import metrics as metrics_mod

HEALTHCHECK_INTERVAL_DEFAULT = 60
HEALTHCHECK_TIMEOUT_DEFAULT = 10
HEALTHCHECK_RETRIES_DEFAULT = 2
CURL_MAX_REDIRS = 5

DEFAULT_SOAP_ENVELOPE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
    'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
    '<soap:Body/></soap:Envelope>'
)

_STATUS_RANK = {"green": 0, "degraded": 1, "red": 2}


def severity_from_failures(attempts: int, retries: int) -> str:
    """The failures → severity rule for an *unhealthy* result, in one place.

        retries <= attempts < retries*3 -> "degraded"
        attempts >= retries*3           -> "red"

    Callers only invoke this once attempts >= retries (the worker loop
    checks that first); anything below is unreachable by contract.
    """
    if attempts < retries:
        raise ValueError(
            f"severity_from_failures called below retry threshold "
            f"(attempts={attempts} < retries={retries})")
    if attempts >= retries * 3:
        return "red"
    return "degraded"


def _safe_host(target: str) -> bool:
    """Allow valid IPv4/IPv6 addresses and hostnames for ping checks. Reject options/shell chars."""
    if not target or not isinstance(target, str):
        return False
    target = target.strip()
    if not target or target.startswith("-"):
        return False
    try:
        ipaddress.ip_address(target)
        return True
    except ValueError:
        pass
    if len(target) > 253:
        return False
    return bool(re.match(
        r'^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$',
        target
    ))


def _safe_url(url: str) -> bool:
    """Allow only http:// and https:// URLs (prevent file://, gopher://, etc.)."""
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.hostname)
    except Exception:
        return False


def _safe_port(port: int) -> bool:
    """Validate port number is in valid range."""
    return isinstance(port, int) and 1 <= port <= 65535


def _first_key(mapping: dict, *keys, default=""):
    """Return the first present key's value, else ``default``.

    The config accepts historical aliases (`failure_string`, `fail_keyword`,
    `degraded_string`, `service_name`, `item_name`, ...) so older config.yaml
    files keep working. Writing ``details.get("a", details.get("b", ...))`` by
    hand produced unreadable nested calls; this keeps the alias lists scannable.
    """
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _codes_or_default(value) -> set[int]:
    """Coerce ``healthy_codes`` to a set of ints, defaulting to {200}.

    Tolerant on purpose: this runs on every worker cycle, so a malformed value
    must not raise. A check whose codes are unusable is better treated as
    "expect 200" than as a crash that takes the whole loop down.
    """
    codes: set[int] = set()
    for item in value or [200]:
        try:
            codes.add(int(item))
        except (TypeError, ValueError):
            continue
    return codes or {200}


def _common_fields(check_type: str, name: str, service: str,
                   interval: int, timeout: int, retries: int) -> dict:
    """The fields every check kind shares (everything but its probe target)."""
    return {
        "type": check_type,
        "service": service or name,
        "interval": max(interval, 1),
        "timeout": max(timeout, 1),
        "retries": max(retries, 1),
    }


def parse_healthchecks(load_config_fn, config_path) -> dict[str, dict]:
    """Reload healthchecks from config.yaml on every call so edits take effect.

    Returns a dict keyed by CHECK name (not service): several checks may point at
    one service, and the worker aggregates their results. Entries that fail
    validation are skipped rather than aborting the whole parse — one bad stanza
    must not stop every other check from running.
    """
    try:
        cfg_data = load_config_fn()
    except Exception as e:
        print(f"Healthcheck config parse error: {e}")
        return {}

    if not isinstance(cfg_data, dict):
        return {}

    hc_raw = cfg_data.get("healthchecks", {}) or {}
    healthchecks: dict[str, dict] = {}

    for name, details in hc_raw.items():
        if not isinstance(details, dict):
            continue
        check_name = str(name).strip()

        check_type = str(details.get("type", "")).strip().lower()
        url = details.get("url")
        host = details.get("host")
        soap_action = _first_key(details, "soap_action", "action")
        soap_body = _first_key(details, "body", "envelope")
        expected_string = _first_key(details, "expected_string", "expected")
        failure_keyword = _first_key(details, "failure_keyword", "failure_string", "fail_keyword")
        degraded_keyword = _first_key(details, "degraded_keyword", "degraded_string", "deg_keyword")
        target_service = _first_key(details, "service", "service_name", "item", "item_name")
        target_service = str(target_service).strip() if target_service else ""

        # Auto-detect check_type if not explicitly set
        if not check_type:
            if soap_action or soap_body:
                check_type = "soap"
            elif host and details.get("port") is not None:
                check_type = "tcp"
            elif host:
                check_type = "ping"
            elif url:
                check_type = "curl"
            else:
                continue

        interval = details.get("interval", HEALTHCHECK_INTERVAL_DEFAULT)
        timeout_val = details.get("timeout", HEALTHCHECK_TIMEOUT_DEFAULT)
        retries = details.get("retries", HEALTHCHECK_RETRIES_DEFAULT)

        # Sanitize numerics (reject non-int/float or negatives)
        try:
            interval = int(interval)
            timeout_val = int(timeout_val)
            retries = int(retries)
        except (TypeError, ValueError):
            continue

        if interval <= 0 or timeout_val <= 0 or retries <= 0:
            continue

        if check_type in ("ping", "icmp"):
            target_host = host or url
            if not target_host or not isinstance(target_host, str):
                continue
            target_host = target_host.strip()
            if not _safe_host(target_host):
                continue
            healthchecks[check_name] = {
                **_common_fields("ping", check_name, target_service,
                                 interval, timeout_val, retries),
                "host": target_host,
            }
        elif check_type == "tcp":
            target_host = host or url
            target_port = details.get("port")
            if not target_host or not isinstance(target_host, str):
                continue
            target_host = target_host.strip()
            if not _safe_host(target_host):
                continue
            if target_port is None or not _safe_port(int(target_port)):
                continue
            healthchecks[check_name] = {
                **_common_fields("tcp", check_name, target_service,
                                 interval, timeout_val, retries),
                "host": target_host,
                "port": int(target_port),
            }
        elif check_type in ("curl", "soap"):
            if not url or not isinstance(url, str) or not url.strip():
                continue
            if not _safe_url(url.strip()):
                continue

            entry = {
                **_common_fields(check_type, check_name, target_service,
                                 interval, timeout_val, retries),
                "url": url.strip(),
                "failure_keyword": str(failure_keyword).strip() if failure_keyword else "",
                "degraded_keyword": str(degraded_keyword).strip() if degraded_keyword else "",
                "healthy_codes": _codes_or_default(details.get("healthy_codes")),
            }
            if check_type == "soap":
                entry.update({
                    "soap_action": str(soap_action).strip() if soap_action else "",
                    "body": str(soap_body) if soap_body else "",
                    "expected_string": str(expected_string).strip() if expected_string else "",
                })
            healthchecks[check_name] = entry

    return healthchecks


def _run_ping_check(host: str, timeout: int) -> bool:
    """Run ping and return True if host responds, False on failure/timeout."""
    try:
        result = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout), "--", host],
            capture_output=True,
            text=True,
            timeout=max(timeout + 2, 5),
        )
        if result.returncode != 0:
            # ping exits 1 for "no reply" and 2 for a usage/name error.
            metrics_mod.note_probe(
                error_class="timeout" if result.returncode == 1 else "probe_error")
            return False
        return True
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        metrics_mod.note_probe(error_class=metrics_mod.classify_exception(exc))
        return False


def _run_tcp_check(host: str, port: int, timeout: int) -> bool:
    """Run TCP connection check and return True if port is open, False on failure/timeout."""
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (socket.timeout, ConnectionRefusedError, OSError) as exc:
        metrics_mod.note_probe(error_class=metrics_mod.classify_exception(exc))
        return False


def _run_soap_check(
    url: str,
    timeout: int,
    soap_action: str = "",
    body: str = "",
    healthy_codes: set[int] | None = None,
    expected_string: str = "",
) -> tuple[bool, int | None]:
    """Run a SOAP POST request via curl and return (is_healthy, status_code)."""
    if healthy_codes is None:
        healthy_codes = {200}

    payload = body.strip() if (body and isinstance(body, str) and body.strip()) else DEFAULT_SOAP_ENVELOPE

    cmd = [
        "curl", "-s", "-w", "\n%{http_code}",
        "-X", "POST",
        "-H", "Content-Type: text/xml; charset=utf-8",
    ]
    if soap_action and isinstance(soap_action, str) and soap_action.strip():
        clean_action = re.sub(r'[\r\n]', '', soap_action.strip())
        cmd.extend(["-H", f"SOAPAction: {clean_action}"])

    cmd.extend([
        "-d", "@-",
        "--proto-default", "http",
        "--proto-redir", "-all,http,https",
        "--max-time", str(timeout),
        "--max-redirs", str(CURL_MAX_REDIRS),
        "-L", "--", url
    ])

    try:
        result = subprocess.run(
            cmd,
            input=payload,
            capture_output=True,
            text=True,
            timeout=max(timeout + 5, CURL_MAX_REDIRS * 2 + 5),
        )
        # curl's exit code is the precise failure classifier (DNS vs refused vs
        # timeout vs TLS); the boolean return value throws that detail away.
        metrics_mod.note_probe(
            error_class=metrics_mod.classify_curl_rc(getattr(result, "returncode", 0)))
        stdout = result.stdout
        if not stdout or "\n" not in stdout:
            metrics_mod.note_probe(error_class="no_response")
            return False, None

        parts = stdout.rsplit("\n", 1)
        resp_body = parts[0]
        code_str = parts[1].strip()
        metrics_mod.note_probe(nbytes=len(resp_body))

        if not code_str.isdigit():
            return False, None

        code = int(code_str)
        metrics_mod.note_probe(http_code=code)
        if code == 0 or code > 599:
            return False, None

        if code not in healthy_codes:
            metrics_mod.note_probe(error_class=metrics_mod.classify_http(code))
            return False, code

        if expected_string and isinstance(expected_string, str) and expected_string.strip():
            if expected_string.strip() not in resp_body:
                metrics_mod.note_probe(error_class="body_mismatch")
                return False, code

        return True, code
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        metrics_mod.note_probe(error_class=metrics_mod.classify_exception(exc))
        return False, None


def _run_curl_check(url: str, timeout: int, failure_keyword: str = "", degraded_keyword: str = "") -> tuple[bool, int | None, str]:
    """Run curl and return (is_healthy, status_code, result_status).
    
    result_status is one of:
    - "green": healthy status code, no failure/degraded keywords
    - "degraded": degraded_keyword found in response body
    - "red": non-healthy status code, curl failure, or failure_keyword found in response body
    """
    cmd = [
        "curl", "-s", "-o", "-", "-w", "\n%{http_code}",
        "--proto-default", "http",
        "--proto-redir", "-all,http,https",
        "--max-time", str(timeout),
        "--max-redirs", str(CURL_MAX_REDIRS),
        "-L", "--", url,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True, text=True, timeout=max(timeout + 5, CURL_MAX_REDIRS * 2 + 5),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        metrics_mod.note_probe(error_class=metrics_mod.classify_exception(exc))
        return False, None, "red"

    # curl's exit code classifies the failure (DNS/refused/timeout/TLS) with
    # far more precision than "no HTTP status came back". getattr because tests
    # (and any stubbed runner) supply results that only carry ``stdout``.
    metrics_mod.note_probe(
        error_class=metrics_mod.classify_curl_rc(getattr(result, "returncode", 0)))

    stdout = result.stdout or ""
    if "\n" not in stdout:
        metrics_mod.note_probe(error_class="no_response")
        return False, None, "red"
    parts = stdout.rsplit("\n", 1)
    resp_body, code_str = parts[0], parts[1].strip()
    metrics_mod.note_probe(nbytes=len(resp_body))
    if not code_str.isdigit():
        return False, None, "red"
    code = int(code_str)
    metrics_mod.note_probe(http_code=code)
    if code == 0 or code > 599:
        return False, None, "red"

    # Red/failure keyword check has highest precedence
    if failure_keyword and isinstance(failure_keyword, str) and failure_keyword.strip():
        if failure_keyword.strip().lower() in resp_body.lower():
            metrics_mod.note_probe(error_class="keyword_failure")
            return False, code, "red"

    # Degraded keyword check
    if degraded_keyword and isinstance(degraded_keyword, str) and degraded_keyword.strip():
        if degraded_keyword.strip().lower() in resp_body.lower():
            metrics_mod.note_probe(error_class="keyword_failure")
            return False, code, "degraded"

    return True, code, "green"


def aggregate_service_status(states) -> str | None:
    """Combine per-check states into one service status: worst known wins.

    A service is only as healthy as its weakest check, so one red check must
    not be masked by another check that is green. That masking was the actual
    bug when multiple checks targeted one service: each check wrote the service
    status itself, so the last writer won and a failing probe could be silently
    overwritten by a passing one.

    Unknown values are ignored (a check that has not run yet must not assert
    health), and ``None`` means "no opinion" — the caller leaves the service
    status untouched rather than inventing a green.

        red      if any check is red
        degraded if any check is degraded (no reds)
        green    if every known check is green
    """
    known = [s for s in states if s in _STATUS_RANK]
    if not known:
        return None
    return max(known, key=lambda s: _STATUS_RANK[s])
