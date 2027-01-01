"""DB-free unit and ASGI tests for webhook signature and payload validation."""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from cadence import config, webhook
from cadence.webhook import _verify_signature, app

SECRET = "test-webhook-secret"


def _sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def _raw_asgi_post(body: bytes, headers: list[tuple[bytes, bytes]]) -> int:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "path": "/webhooks/github",
        "raw_path": b"/webhooks/github",
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "headers": headers,
    }
    sent = False

    async def receive() -> dict[str, object]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status = 0

    async def send(message: dict[str, object]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = int(message["status"])  # type: ignore[arg-type]

    await app(scope, receive, send)
    return status


@pytest.fixture(autouse=True)
def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config.settings, "webhook_secret", SECRET)


class TestVerifySignature:
    def test_accepts_matching_signature(self) -> None:
        body = b'{"action":"completed"}'
        assert _verify_signature(body, _sign(body), SECRET) is True

    def test_rejects_missing_or_wrong_prefix(self) -> None:
        body = b"{}"
        assert _verify_signature(body, None, SECRET) is False
        assert _verify_signature(body, "", SECRET) is False
        assert _verify_signature(body, "sha1=deadbeef", SECRET) is False

    def test_rejects_wrong_digest(self) -> None:
        body = b"{}"
        assert _verify_signature(body, _sign(body, secret="other"), SECRET) is False

    @pytest.mark.parametrize(
        "sig",
        [
            "sha256=\xe9" + "0" * 63,
            "sha256=caf\xe9",
            "sha256=🔐",
        ],
    )
    def test_rejects_non_ascii_signature_without_raising(self, sig: str) -> None:
        assert _verify_signature(b"{}", sig, SECRET) is False


class TestWebhookRequestValidation:
    async def test_non_ascii_signature_header_returns_401_not_500(self) -> None:
        status = await _raw_asgi_post(
            b"{}",
            [
                (b"x-hub-signature-256", b"sha256=\xe9" + b"0" * 63),
                (b"x-github-delivery", b"delivery-non-ascii"),
                (b"x-github-event", b"ping"),
            ],
        )
        assert status == 401

    @pytest.mark.parametrize("raw_body", [b"[]", b"null", b'"hello"', b"42", b"true"])
    def test_non_object_json_payload_returns_400_and_never_records(
        self, monkeypatch: pytest.MonkeyPatch, raw_body: bytes
    ) -> None:
        calls: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            webhook,
            "_record_delivery",
            lambda delivery_id, event, payload: calls.append((delivery_id, event, payload)),
        )
        client = TestClient(app)
        resp = client.post(
            "/webhooks/github",
            content=raw_body,
            headers={
                "X-Hub-Signature-256": _sign(raw_body),
                "X-GitHub-Delivery": "delivery-non-dict",
                "X-GitHub-Event": "ping",
            },
        )
        assert resp.status_code == 400
        assert calls == []

    def test_valid_object_json_payload_reaches_record_delivery(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            webhook,
            "_record_delivery",
            lambda delivery_id, event, payload: calls.append((delivery_id, event, payload)),
        )
        payload = {"zen": "Keep it logically awesome."}
        raw_body = json.dumps(payload).encode()
        client = TestClient(app)
        resp = client.post(
            "/webhooks/github",
            content=raw_body,
            headers={
                "X-Hub-Signature-256": _sign(raw_body),
                "X-GitHub-Delivery": "delivery-ok",
                "X-GitHub-Event": "ping",
            },
        )
        assert resp.status_code == 200
        assert calls == [("delivery-ok", "ping", payload)]

    def test_invalid_json_returns_400(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            webhook,
            "_record_delivery",
            lambda delivery_id, event, payload: calls.append((delivery_id, event, payload)),
        )
        raw_body = b"{not-json"
        client = TestClient(app)
        resp = client.post(
            "/webhooks/github",
            content=raw_body,
            headers={
                "X-Hub-Signature-256": _sign(raw_body),
                "X-GitHub-Delivery": "delivery-bad-json",
                "X-GitHub-Event": "ping",
            },
        )
        assert resp.status_code == 400
        assert calls == []
