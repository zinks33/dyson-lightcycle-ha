"""Tests for the LTK handshake cryptography (ported from crypto.test.ts)."""

import pytest

from custom_components.dyson_lightcycle.lib.crypto import (
    build_reauth_payload_a,
    build_reauth_payload_c,
    derive_aes_key,
    derive_sensitive_key,
    format_ltk,
    hkdf_sha256,
    parse_ltk,
    parse_reauth_payload_b,
    seal_block,
    unseal_block,
    uuid_to_bytes,
)


def _hex(value: str) -> bytes:
    return bytes.fromhex("".join(value.split()))


LTK = _hex("000102030405060708090a0b0c0d0e0f")
ACCOUNT_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"


class TestHkdfSha256:
    # RFC 5869 Appendix A test vectors.
    def test_matches_rfc5869_test_case_1(self):
        okm = hkdf_sha256(
            bytes([0x0B]) * 22,
            _hex("000102030405060708090a0b0c"),
            _hex("f0f1f2f3f4f5f6f7f8f9"),
            42,
        )
        assert okm.hex() == (
            "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865"
        )

    def test_matches_rfc5869_test_case_2_longer_inputs(self):
        ikm = bytes(range(80))
        salt = bytes(0x60 + i for i in range(80))
        info = bytes(0xB0 + i for i in range(80))
        okm = hkdf_sha256(ikm, salt, info, 82)
        assert okm.hex() == (
            "b11e398dc80327a1c8e7f78c596a4934"
            "4f012eda2d4efad8a050cc4c19afa97c"
            "59045a99cac7827271cb41c65e590e09"
            "da3275600c2f09b8367793a9aca3db71"
            "cc30c58179ec3e87c14c01d5c1f3434f"
            "1d87"
        )

    def test_matches_rfc5869_test_case_3_empty_salt_and_info(self):
        okm = hkdf_sha256(bytes([0x0B]) * 22, b"", b"", 42)
        assert okm.hex() == (
            "8da4e775a563c18f715f802a063c5a31b8a11f5c5ee1879ec3454e5f3c738d2d9d201395faa4b61a96c8"
        )


class TestKeyDerivation:
    def test_derives_pinned_handshake_key(self):
        assert derive_aes_key(LTK).hex() == "74a3611f8410f8efbf17a960dd1401e5"

    def test_derives_pinned_sensitive_settings_key(self):
        assert derive_sensitive_key(LTK).hex() == "03d91ce42027a342dc246eb04c7bbeb2"

    def test_uses_two_different_info_strings_so_keys_differ(self):
        assert derive_aes_key(LTK) != derive_sensitive_key(LTK)

    def test_rejects_ltk_that_is_not_16_bytes(self):
        with pytest.raises(ValueError, match="16 bytes"):
            derive_aes_key(bytes(15))


class TestLtkAndAccountIdParsing:
    def test_parses_32_hex_characters(self):
        parsed = parse_ltk("000102030405060708090A0B0C0D0E0F")
        assert format_ltk(parsed) == "000102030405060708090a0b0c0d0e0f"

    def test_tolerates_separators(self):
        parsed = parse_ltk("00:01:02:03:04:05:06:07:08:09:0a:0b:0c:0d:0e:0f")
        assert parsed.hex() == "000102030405060708090a0b0c0d0e0f"

    def test_rejects_wrong_lengths(self):
        with pytest.raises(ValueError, match="32 hex"):
            parse_ltk("abcd")
        with pytest.raises(ValueError, match="32 hex"):
            parse_ltk("zz" * 16)

    def test_converts_uuids_to_16_bytes_and_rejects_garbage(self):
        assert uuid_to_bytes(ACCOUNT_ID).hex() == "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
        with pytest.raises(ValueError, match="invalid account UUID") as excinfo:
            uuid_to_bytes("not-a-uuid")
        assert "not-a-uuid" not in str(excinfo.value)


class TestSealUnseal:
    def test_matches_pinned_encrypt_then_mac_vector(self):
        key = derive_aes_key(LTK)
        iv = _hex("101112131415161718191a1b1c1d1e1f")
        plaintext = _hex("202122232425262728292a2b2c2d2e2f")
        sealed = seal_block(key, plaintext, iv)
        assert sealed.hex() == (
            "101112131415161718191a1b1c1d1e1f"
            "a5e33bbe86d621d309581714bd7edb2b"
            "df925f7604a5469e2cbfe8ce6a49395b"
            "2428159a6b64d1bcd5053045c5ce8aed"
        )
        assert len(sealed) == 64
        assert unseal_block(key, sealed) == plaintext

    def test_roundtrips_multi_block_plaintexts(self):
        key = derive_aes_key(LTK)
        plaintext = LTK + LTK
        sealed = seal_block(key, plaintext)
        assert len(sealed) == 16 + 32 + 32
        assert unseal_block(key, sealed) == plaintext

    def test_returns_none_for_modified_ciphertext_or_mac(self):
        key = derive_aes_key(LTK)
        sealed = seal_block(key, LTK)
        tampered_ciphertext = bytearray(sealed)
        tampered_ciphertext[20] ^= 0x01
        assert unseal_block(key, bytes(tampered_ciphertext)) is None
        tampered_mac = bytearray(sealed)
        tampered_mac[-1] ^= 0x01
        assert unseal_block(key, bytes(tampered_mac)) is None
        assert unseal_block(derive_aes_key(bytes([1]) * 16), sealed) is None

    def test_rejects_malformed_inputs(self):
        key = derive_aes_key(LTK)
        with pytest.raises(ValueError, match="multiple of 16"):
            seal_block(key, bytes(15))
        with pytest.raises(ValueError, match="non-empty"):
            seal_block(key, b"")
        assert unseal_block(key, bytes(10)) is None


class TestReauthHandshakePayloads:
    def test_builds_82_byte_payload_a(self):
        key = derive_aes_key(LTK)
        nonce = _hex("aaaaaaaabbbbbbbbccccccccdddddddd")
        payload = build_reauth_payload_a(ACCOUNT_ID, key, nonce)
        assert len(payload) == 82
        assert payload[:16].hex() == "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
        assert payload[16:18].hex() == "0000"
        assert unseal_block(key, payload[18:]) == nonce

    def test_parses_payload_b_verifies_hmac_and_nonce(self):
        key = derive_aes_key(LTK)
        nonce = _hex("aaaaaaaaaaaaaaaabbbbbbbbbbbbbbbb")
        challenge = _hex("ccccccccccccccccdddddddddddddddd")
        sealed = seal_block(key, nonce + challenge)
        payload_b = b"\x00\x00" + sealed
        assert len(payload_b) == 82

        assert parse_reauth_payload_b(key, payload_b, nonce) == challenge

        # Wrong nonce (e.g. a replayed reply) is rejected.
        with pytest.raises(ValueError, match="did not echo our nonce"):
            parse_reauth_payload_b(key, payload_b, bytes([0x11]) * 16)

        # Wrong LTK fails the MAC check.
        with pytest.raises(ValueError, match="HMAC"):
            parse_reauth_payload_b(derive_aes_key(bytes([9]) * 16), payload_b, nonce)

        # Truncated payload is rejected.
        with pytest.raises(ValueError, match="too short"):
            parse_reauth_payload_b(key, payload_b[:20], nonce)

        # Firmware that omits the MAC still works.
        without_mac = b"\x00\x00" + sealed[: 16 + 32]
        assert parse_reauth_payload_b(key, without_mac, nonce) == challenge

    def test_builds_66_byte_payload_c_that_opens_to_challenge(self):
        key = derive_aes_key(LTK)
        challenge = _hex("ccccccccccccccccdddddddddddddddd")
        payload = build_reauth_payload_c(key, challenge)
        assert len(payload) == 66
        assert payload[:2].hex() == "0000"
        assert unseal_block(key, payload[2:]) == challenge
