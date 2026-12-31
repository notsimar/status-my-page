"""D4: proxy-aware client-IP keying for login lockout and rate limits.

Behind a reverse proxy every request arrives from the proxy's address; limits
must key on the forwarded client, but only when the direct peer is a trusted
proxy — otherwise a directly exposed app can be spoofed into dodging lockouts.
"""
import pytest

import constants
import statuspage.auth as auth_mod

BAD = {"user": "admin", "pass": "wrong-password"}
GOOD = {"user": "admin", "pass": "testpass"}


def _login(client, remote: str, xff: str, creds: dict):
    return client.post(
        "/login", json=creds,
        headers={"X-Forwarded-For": xff},
        environ_base={"REMOTE_ADDR": remote},
    )


class TestProxyRateLimitKeying:
    def test_trusted_proxy_keys_lockout_per_forwarded_client(self, client, monkeypatch):
        monkeypatch.setenv("STATUS_TRUST_PROXY", "10.0.0.5")
        ip_a, ip_b = "203.0.113.10", "203.0.113.11"
        try:
            for _ in range(constants.MAX_LOGIN_ATTEMPTS):
                r = _login(client, "10.0.0.5", ip_a, BAD)
                assert r.status_code == 401
            # Locked out for client A ...
            assert _login(client, "10.0.0.5", ip_a, GOOD).status_code == 429
            # ... but client B behind the same proxy still logs in.
            r = _login(client, "10.0.0.5", ip_b, GOOD)
            assert r.status_code == 200, r.get_json()
        finally:
            for ip in (ip_a, ip_b):
                auth_mod._failed_logins.pop(ip, None)
                auth_mod._lockout_until.pop(ip, None)

    def test_trusted_proxy_with_appended_chain_keys_on_real_client(self, client, monkeypatch):
        monkeypatch.setenv("STATUS_TRUST_PROXY", "10.0.0.5")
        real_client = "192.0.2.44"
        spoof = "203.0.113.77"
        try:
            for _ in range(constants.MAX_LOGIN_ATTEMPTS):
                # Client-supplied leftmost + nginx-appended real client.
                r = _login(client, "10.0.0.5", f"{spoof}, {real_client}", BAD)
                assert r.status_code == 401
            # Rotating the spoofed prefix must not dodge the lockout.
            r = _login(client, "10.0.0.5", f"203.0.113.78, {real_client}", GOOD)
            assert r.status_code == 429
        finally:
            for ip in (real_client, spoof):
                auth_mod._failed_logins.pop(ip, None)
                auth_mod._lockout_until.pop(ip, None)

    def test_untrusted_peer_cannot_spoof_forwarded_ip(self, client, monkeypatch):
        monkeypatch.setenv("STATUS_TRUST_PROXY", "10.0.0.5")
        peer = "192.0.2.50"
        try:
            for i in range(constants.MAX_LOGIN_ATTEMPTS):
                r = _login(client, peer, f"203.0.113.{20 + i}", BAD)
                assert r.status_code == 401
            # Rotating the spoofed header must not dodge the lockout.
            r = _login(client, peer, "203.0.113.99", GOOD)
            assert r.status_code == 429
        finally:
            auth_mod._failed_logins.pop(peer, None)
            auth_mod._lockout_until.pop(peer, None)
