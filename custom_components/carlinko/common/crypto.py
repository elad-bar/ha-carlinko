"""CarLinko remote-control payload crypto and T-Box verdict parsing.

Ported from GodrezJr2/openlinko (issues #18 and #26).
Keep HA-free — no homeassistant imports.

T-Box firmware (>= 2.3.1_051A01R, ~Nov 2026) rejects plain 74xxyy control
commands with a bare "<deviceSn>__7404". The official app (v1.14.10) encrypts
74xx actuation commands with AES-128-ECB:

  frame      = bytes.fromhex(opcode) + VIN.ascii + userId.ascii
               (zero-padded to a 16-byte multiple — NOT PKCS7)
  randomHex  = 8 random bytes as 16 lowercase hex chars (per command)
  key        = bytes.fromhex("A0F47CB6677BE6A3" + randomHex)
  data field = "66" + randomHex + hex(AES-128-ECB(key).encrypt(frame))

Init commands (2301, 24, 77) remain unencrypted.
"""

from __future__ import annotations

import os
from typing import Any

# ---- Pure-Python AES-128 (encrypt only, ECB) --------------------------------


def _init_sbox() -> list[int]:
    p = q = 1
    sbox = [0] * 256
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF
        q ^= 0x09 if q & 0x80 else 0
        q &= 0xFF
        xf = (
            q
            ^ ((q << 1) | (q >> 7))
            ^ ((q << 2) | (q >> 6))
            ^ ((q << 3) | (q >> 5))
            ^ ((q << 4) | (q >> 4))
            ^ 0x63
        )
        sbox[p] = xf & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


_SBOX = _init_sbox()
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _mul(a: int, b: int) -> int:
    r = 0
    for _ in range(8):
        if b & 1:
            r ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return r & 0xFF


def _key_expansion(key: bytes) -> list[list[int]]:
    if len(key) != 16:
        raise ValueError(f"AES-128 key must be 16 bytes, got {len(key)}")
    w = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(w[i - 1])
        if i % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // 4 - 1]
        w.append([w[i - 4][j] ^ temp[j] for j in range(4)])
    return [sum((w[r * 4 + c] for c in range(4)), []) for r in range(11)]


def _add_round_key(s: list[int], rk: list[int]) -> list[int]:
    return [s[i] ^ rk[i] for i in range(16)]


def _sub_bytes(s: list[int]) -> list[int]:
    return [_SBOX[b] for b in s]


def _shift_rows(s: list[int]) -> list[int]:
    o = [0] * 16
    for r in range(4):
        for c in range(4):
            o[r + 4 * c] = s[r + 4 * ((c + r) % 4)]
    return o


def _mix_columns(s: list[int]) -> list[int]:
    o = [0] * 16
    for c in range(4):
        col = s[4 * c : 4 * c + 4]
        o[4 * c + 0] = _mul(col[0], 2) ^ _mul(col[1], 3) ^ col[2] ^ col[3]
        o[4 * c + 1] = col[0] ^ _mul(col[1], 2) ^ _mul(col[2], 3) ^ col[3]
        o[4 * c + 2] = col[0] ^ col[1] ^ _mul(col[2], 2) ^ _mul(col[3], 3)
        o[4 * c + 3] = _mul(col[0], 3) ^ col[1] ^ col[2] ^ _mul(col[3], 2)
    return o


def _state_from_block(block16: bytes | list[int]) -> list[int]:
    s = [0] * 16
    for k in range(16):
        s[(k % 4) + 4 * (k // 4)] = block16[k]
    return s


def _encrypt_block(block16: bytes, round_keys: list[list[int]]) -> bytes:
    s = _state_from_block(block16)
    s = _add_round_key(s, _state_from_block(round_keys[0]))
    for rnd in range(1, 10):
        s = _sub_bytes(s)
        s = _shift_rows(s)
        s = _mix_columns(s)
        s = _add_round_key(s, _state_from_block(round_keys[rnd]))
    s = _sub_bytes(s)
    s = _shift_rows(s)
    s = _add_round_key(s, _state_from_block(round_keys[10]))
    out = [0] * 16
    for k in range(16):
        out[k] = s[(k % 4) + 4 * (k // 4)]
    return bytes(out)


def encrypt_ecb(key: bytes, data: bytes) -> bytes:
    """Encrypt 16-byte-aligned plaintext with AES-128-ECB."""
    if len(data) % 16 != 0:
        raise ValueError(f"AES-ECB data length must be multiple of 16, got {len(data)}")
    rk = _key_expansion(key)
    return b"".join(
        _encrypt_block(data[i : i + 16], rk) for i in range(0, len(data), 16)
    )


# ---- CarLinko payload & verdict helpers -------------------------------------

_FIXED_KEY_HEX = "A0F47CB6677BE6A3"

# T-Box A/C refusal codes (from CarLinko app module_en.json)
AC_REFUSALS: dict[str, str] = {
    "2A": "Vehicle in motion",
    "93": "Vehicle not in remote mode",
    "23": "Vehicle is started",
    "94": "High-voltage fault",
    "95": "Battery too low",
    "96": "Key detected inside the car",
    "22": "A door is unlocked",
    "99": "T-Box authentication failed",
    "9A": "Not in P",
    "9B": "Hazard lights are on",
}


def build_control_payload(
    opcode: str,
    vin: str,
    user_id: str,
    rand: bytes | None = None,
) -> str:
    """Build the AES-128-ECB encrypted 'data' field for POST /user/vehicle/remoteControl."""
    frame = (
        bytes.fromhex(opcode) + str(vin).encode("ascii") + str(user_id).encode("ascii")
    )
    pad = (-len(frame)) % 16
    frame += b"\x00" * pad
    rb = rand if rand is not None else os.urandom(8)
    rh = rb.hex()
    key = bytes.fromhex(_FIXED_KEY_HEX + rh)
    ct = encrypt_ecb(key, frame)
    return "66" + rh + ct.hex()


def is_frame_rejected(opcode: str, response: dict[str, Any]) -> bool:
    """True only when the T-Box rejected the frame format itself (e.g. '__7404').

    Nothing was actuated when this returns True, so falling back to the alternate
    encoding mode cannot double-trigger a command.
    """
    code = str(response.get("code") or "")
    if code not in ("0000", "0") or not str(opcode).upper().startswith("74"):
        return False
    tail = str(response.get("data") or "").split("__")[-1].upper()
    return tail.startswith("74") and len(tail) == 4


def control_verdict(opcode: str, data: Any) -> tuple[bool, str | None, str | None]:
    """Parse T-Box reply '<deviceSn>__74<CMD><STATE><RESULT>' into (accepted, code, reason)."""
    op = str(opcode or "").upper()
    tail = str(data or "").split("__")[-1].upper()

    # Bare 2-byte "74RR" reply (e.g. "7404"): T-Box rejected the command frame itself.
    if (
        op.startswith("74")
        and len(op) == 6
        and tail.startswith("74")
        and len(tail) == 4
    ):
        return False, tail[2:4], f"Car control system error (0x{tail[2:4]})"

    if (
        not op.startswith("74")
        or len(op) != 6
        or not tail.startswith(op)
        or len(tail) < 8
    ):
        return True, None, None

    res = tail[6:8]
    if res == "00":
        return True, res, None
    if res == "44":
        return (
            False,
            res,
            "No operation permission (0x44): session stale or account not authorised on T-Box",
        )
    reason = AC_REFUSALS.get(res) if op[2:4] == "10" else None
    return False, res, reason or f"Car refused (code 0x{res})"


# Self-test AES-128 core against FIPS-197 Appendix B test vector at import time.
_tv = encrypt_ecb(
    bytes.fromhex("000102030405060708090a0b0c0d0e0f"),
    bytes.fromhex("00112233445566778899aabbccddeeff"),
)
if _tv.hex() != "69c4e0d86a7b0430d8cdb78070b4c55a":
    raise RuntimeError(f"AES-128 self-test failed: {_tv.hex()}")
