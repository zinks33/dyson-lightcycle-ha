"""Cryptography for the Dyson LTK re-authentication handshake.

This is not AES-GCM: the MyDyson app derives a 16-byte key from the per-lamp
long-term key (LTK) with HKDF-SHA256, then seals data with unpadded
AES-128-CBC followed by HMAC-SHA256 over the ciphertext (encrypt-then-MAC,
one key for both roles).
"""

import hmac
import os
import re

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import hmac as crypto_hmac
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

BLOCK = 16
MAC_LENGTH = 32

# HKDF info for the handshake key ("USER_AUTH_AES" + three NUL bytes).
_INFO_USER_AUTH = b"USER_AUTH_AES\x00\x00\x00"
# HKDF info for sealed lamp settings such as year of birth.
_INFO_SENSITIVE_STATE = b"SENSITIVE_STATE\x00"


class ReauthPayloadError(ValueError):
    """Malformed or unusable re-auth reply B."""


class ReauthHmacError(ReauthPayloadError):
    """Re-auth reply B failed HMAC verification (definitely the wrong LTK)."""


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    """Generic HKDF-SHA256 (RFC 5869) truncated to ``length`` bytes."""
    if length <= 0 or length > 255 * 32:
        raise ValueError(f"unsupported HKDF output length: {length}")
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=length,
        salt=salt or None,
        info=info,
    )
    return hkdf.derive(bytes(ikm))


def _require_ltk(ltk: bytes) -> None:
    if len(ltk) != BLOCK:
        raise ValueError(f"LTK must be {BLOCK} bytes, got {len(ltk)}")


def derive_aes_key(ltk: bytes) -> bytes:
    """Derive the 16-byte AES/HMAC key used by the re-authentication handshake."""
    _require_ltk(ltk)
    return hkdf_sha256(ltk, b"", _INFO_USER_AUTH, BLOCK)


def derive_sensitive_key(ltk: bytes) -> bytes:
    """Derive the 16-byte key protecting the lamp's encrypted settings."""
    _require_ltk(ltk)
    return hkdf_sha256(ltk, b"", _INFO_SENSITIVE_STATE, BLOCK)


def parse_ltk(value: str) -> bytes:
    """Parse a 32-hex-character LTK into bytes; separators are tolerated."""
    hex_string = re.sub(r"[^0-9a-fA-F]", "", value)
    if len(hex_string) != 32:
        raise ValueError(
            f"LTK must be 32 hex characters (16 bytes), got {len(hex_string)} hex characters"
        )
    return bytes.fromhex(hex_string)


def format_ltk(ltk: bytes) -> str:
    """Format an LTK as lowercase hex."""
    _require_ltk(ltk)
    return bytes(ltk).hex()


def uuid_to_bytes(uuid: str) -> bytes:
    """Parse a Dyson account GUID (any common UUID spelling) into 16 bytes."""
    hex_string = re.sub(r"[^0-9a-fA-F]", "", uuid)
    if len(hex_string) != 32:
        raise ValueError("invalid account UUID")
    return bytes.fromhex(hex_string)


def _hmac_sha256(key: bytes, data: bytes) -> bytes:
    signer = crypto_hmac.HMAC(key, hashes.SHA256())
    signer.update(data)
    return signer.finalize()


def seal_block(key: bytes, plaintext: bytes, iv: bytes | None = None) -> bytes:
    """Seal block-aligned plaintext as IV || AES-128-CBC(pt) || HMAC-SHA256(ct)."""
    if iv is None:
        iv = os.urandom(BLOCK)
    if len(iv) != BLOCK:
        raise ValueError(f"IV must be {BLOCK} bytes, got {len(iv)}")
    if len(plaintext) == 0 or len(plaintext) % BLOCK != 0:
        raise ValueError(
            f"plaintext must be a non-empty multiple of {BLOCK} bytes, got {len(plaintext)}"
        )
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(plaintext) + encryptor.finalize()
    return iv + ciphertext + _hmac_sha256(key, ciphertext)


def unseal_block(key: bytes, sealed: bytes) -> bytes | None:
    """Open a sealed block after checking its MAC in constant time.

    Returns ``None`` instead of raising for malformed input or a bad MAC
    (a bad MAC almost always means the wrong LTK, not an attack).
    """
    ciphertext_length = len(sealed) - BLOCK - MAC_LENGTH
    if ciphertext_length <= 0 or ciphertext_length % BLOCK != 0:
        return None
    iv = sealed[:BLOCK]
    ciphertext = sealed[BLOCK : BLOCK + ciphertext_length]
    mac = sealed[BLOCK + ciphertext_length :]
    if not hmac.compare_digest(_hmac_sha256(key, ciphertext), mac):
        return None
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(ciphertext) + decryptor.finalize()


def build_reauth_payload_a(
    account_id: str,
    key: bytes,
    nonce: bytes | None = None,
) -> bytes:
    """Build Payload A (0x06, 82 bytes): GUID || 00 00 || seal(nonce)."""
    if nonce is None:
        nonce = os.urandom(BLOCK)
    if len(nonce) != BLOCK:
        raise ValueError(f"nonce must be {BLOCK} bytes, got {len(nonce)}")
    return uuid_to_bytes(account_id) + b"\x00\x00" + seal_block(key, nonce)


def build_reauth_payload_c(key: bytes, challenge: bytes) -> bytes:
    """Build Payload C (0x08, 66 bytes): 00 00 || seal(challenge)."""
    if len(challenge) != BLOCK:
        raise ValueError(f"challenge must be {BLOCK} bytes, got {len(challenge)}")
    return b"\x00\x00" + seal_block(key, challenge)


def parse_reauth_payload_b(
    key: bytes,
    payload: bytes,
    nonce: bytes | None = None,
) -> bytes:
    """Recover the lamp's challenge from Payload B (0x07).

    Layout: ``00 00 || IV(16) || ciphertext(32) || HMAC(32)``; the MAC is
    absent on some firmware. The ciphertext decrypts to our echoed nonce
    followed by the challenge.
    """
    if len(payload) < 2 + BLOCK + 2 * BLOCK:
        raise ReauthPayloadError(
            f"re-auth reply B too short ({len(payload)} bytes) - "
            "the lamp likely rejected the handshake"
        )
    iv = payload[2 : 2 + BLOCK]
    ciphertext = payload[2 + BLOCK : 2 + BLOCK + 2 * BLOCK]
    mac = payload[2 + BLOCK + 2 * BLOCK :]

    if len(mac) == MAC_LENGTH:
        expected = _hmac_sha256(key, ciphertext)
        if not hmac.compare_digest(mac, expected):
            raise ReauthHmacError(
                "re-auth reply B failed HMAC verification - the LTK is wrong or corrupted"
            )
    elif len(mac) != 0:
        raise ReauthPayloadError(f"re-auth reply B has an unexpected MAC length ({len(mac)})")

    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    plaintext = decryptor.update(ciphertext) + decryptor.finalize()
    echoed_nonce = plaintext[:BLOCK]
    challenge = plaintext[BLOCK : 2 * BLOCK]
    if nonce is not None and not hmac.compare_digest(echoed_nonce, nonce):
        raise ReauthPayloadError("re-auth reply B did not echo our nonce")
    return challenge
