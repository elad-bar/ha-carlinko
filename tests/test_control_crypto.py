"""Tests for AES-128-ECB remote control crypto, verdict parsing, and ApiClient retries."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.carlinko.common.crypto import (
    build_control_payload,
    control_verdict,
    encrypt_ecb,
    is_frame_rejected,
)
from custom_components.carlinko.managers.api_client import ApiClient


class _FakeStore:
    def __init__(self, data: dict) -> None:
        self.data = dict(data)

    def load(self) -> dict:
        return self.data

    def set_token(self, token: str) -> dict:
        self.data["token"] = token
        return self.data

    def update(self, **kwargs) -> dict:
        self.data.update(kwargs)
        return self.data

    def get_vehicles(self) -> dict:
        return dict(self.data.get("vehicles") or {})

    def get_vehicle_meta(self, vehicle_id: str) -> dict:
        return dict(self.get_vehicles().get(str(vehicle_id)) or {})


def _make_client(store_data: dict) -> ApiClient:
    return ApiClient(
        "user@example.com",
        "secret",
        "sea",
        _FakeStore(store_data),
        MagicMock(),
    )


def test_aes_fips197_vector() -> None:
    ct = encrypt_ecb(
        bytes.fromhex("000102030405060708090a0b0c0d0e0f"),
        bytes.fromhex("00112233445566778899aabbccddeeff"),
    )
    assert ct.hex() == "69c4e0d86a7b0430d8cdb78070b4c55a"


@pytest.mark.parametrize(
    ("opcode", "captured"),
    [
        (
            "741001",
            "665b860f36237770bc9e20d41399792a5cfd304f234dbd081a007dc9cef3b81634465e4e5d2e470785",
        ),
        (
            "741000",
            "66d605e8d5dfef0987565af8d5caf3d921d37a1d6be606fcb6400a930baa03acbf56180cf760cf2f26",
        ),
        (
            "741001",
            "6626f9f0c671271a8c956a30579874df39eb415e5cd42730010bb982060d174e1d89b690206231224e",
        ),
    ],
)
def test_build_control_payload_matches_captured_frames(
    opcode: str, captured: str
) -> None:
    rand_bytes = bytes.fromhex(captured)[1:9]
    got = build_control_payload(opcode, "MF7HD27B8TJ014064", "88504", rand=rand_bytes)
    assert got == captured


def test_control_verdict_and_frame_rejection() -> None:
    assert control_verdict("740100", "SEA1259A27000767__74010000") == (True, "00", None)
    assert control_verdict("740100", "SEA1259A27000767__7404") == (
        False,
        "04",
        "Car control system error (0x04)",
    )
    ok, code, reason = control_verdict("740100", "SEA1259A27000767__74010044")
    assert (ok, code) == (False, "44")
    assert reason is not None and "0x44" in reason
    assert control_verdict("741001", "SEA1259A27000767__7410012A") == (
        False,
        "2A",
        "Vehicle in motion",
    )
    assert control_verdict("2301", "SEA1259A27000767__2301") == (True, None, None)

    assert is_frame_rejected(
        "740100", {"code": "0000", "data": "SEA1259A27000767__7404"}
    )
    assert not is_frame_rejected(
        "740100", {"code": "0000", "data": "SEA1259A27000767__74010044"}
    )
    assert not is_frame_rejected(
        "2301", {"code": "0000", "data": "SEA1259A27000767__7404"}
    )


@pytest.mark.asyncio
async def test_send_control_encrypts_and_caches_user_id() -> None:
    client = _make_client(
        {
            "token": "tok-1",
            "vehicles": {
                "v1": {
                    "vehicle_id": "v1",
                    "device_sn": "SN1",
                    "vin": "MF7HD27B8TJ014064",
                }
            },
        }
    )
    seen_posts: list[dict] = []

    async def fake_get(path: str, **_kwargs) -> dict:
        if path == "/user/info":
            return {"code": "0000", "data": {"id": 88504}}
        return {"code": "0000", "data": {}}

    async def fake_post(path: str, body: dict, **_kwargs) -> dict:
        seen_posts.append({"path": path, "body": dict(body)})
        return {"code": "0000", "data": "SN1__74100100"}

    client._get = fake_get  # type: ignore[method-assign]
    client._post = fake_post  # type: ignore[method-assign]

    res = await client.send_control("741001", vehicle_id="v1")
    assert res["code"] == "0000"
    assert res["mode"] == "encrypted"
    assert client.store.data["user_id"] == "88504"
    assert len(seen_posts) == 1
    payload_data = seen_posts[0]["body"]["data"]
    assert payload_data.startswith("66")
    assert len(payload_data) == 82
    assert "GET /user/info" not in client.query_log_for_diagnostics()["account"]


@pytest.mark.asyncio
async def test_send_control_falls_back_to_plain_on_frame_rejected() -> None:
    client = _make_client(
        {
            "token": "tok-1",
            "user_id": "88504",
            "vehicles": {
                "v1": {
                    "vehicle_id": "v1",
                    "device_sn": "SN1",
                    "vin": "MF7HD27B8TJ014064",
                }
            },
        }
    )
    sent_data: list[str] = []

    async def fake_post(_path: str, body: dict, **_kwargs) -> dict:
        sent_data.append(body["data"])
        if len(sent_data) == 1:
            return {"code": "0000", "data": "SN1__7404"}
        return {"code": "0000", "data": "SN1__74010000"}

    client._post = fake_post  # type: ignore[method-assign]

    res = await client.send_control("740100", vehicle_id="v1")
    assert len(sent_data) == 2
    assert sent_data[0].startswith("66")
    assert sent_data[1] == "740100"
    assert res["mode"] == "plain-fallback"
    assert client.store.data.get("control_plain") is True


@pytest.mark.asyncio
async def test_send_control_retries_once_on_0x44() -> None:
    client = _make_client(
        {
            "token": "stale-tok",
            "user_id": "88504",
            "vehicles": {
                "v1": {
                    "vehicle_id": "v1",
                    "device_sn": "SN1",
                    "vin": "MF7HD27B8TJ014064",
                }
            },
        }
    )
    sent: list[tuple[str, str]] = []
    login_mock = AsyncMock(return_value="fresh-tok")

    async def fake_login() -> str:
        tok = await login_mock()
        client.token = tok
        client.store.set_token(tok)
        return tok

    async def fake_get(path: str, **_kwargs) -> dict:
        if path == "/user/info":
            return {"code": "0000", "data": {"id": 88504}}
        return {"code": "0000", "data": {}}

    async def fake_post(_path: str, body: dict, **kwargs) -> dict:
        sent.append((kwargs.get("token") or "", body["data"]))
        if len(sent) == 1:
            return {"code": "0000", "data": "SN1__74020044"}
        return {"code": "0000", "data": "SN1__74020000"}

    client.login = fake_login  # type: ignore[method-assign]
    client._get = fake_get  # type: ignore[method-assign]
    client._post = fake_post  # type: ignore[method-assign]

    res = await client.send_control("740200", vehicle_id="v1")
    assert login_mock.await_count == 1
    assert len(sent) == 2
    assert sent[0][0] == "stale-tok"
    assert sent[1][0] == "fresh-tok"
    assert sent[0][1] != sent[1][1]
    assert res["relogin_retried"] is True
    assert res["data"] == "SN1__74020000"


@pytest.mark.asyncio
async def test_send_control_leaves_init_commands_plain() -> None:
    client = _make_client(
        {
            "token": "tok-1",
            "user_id": "88504",
            "vehicles": {
                "v1": {
                    "vehicle_id": "v1",
                    "device_sn": "SN1",
                    "vin": "MF7HD27B8TJ014064",
                }
            },
        }
    )
    response = MagicMock()
    response.status = 200
    response.json = AsyncMock(return_value={"code": "0000", "data": "SN1__2301"})
    client.session.post = MagicMock(return_value=MagicMock())
    client.session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    client.session.post.return_value.__aexit__ = AsyncMock(return_value=None)

    res = await client.send_control("2301", vehicle_id="v1")
    payload = json.loads(client.session.post.call_args.kwargs["data"])
    assert payload["data"] == "2301"
    assert res["mode"] == "plain"
