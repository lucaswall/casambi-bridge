"""The library-backed primitives against their standards' own vectors, then the Casambi transport
against vectors produced by casambi-bt 0.4.0b5's Encryptor and handshake code with synthetic keys:
network key 30..3f, device nonce a0..af, and P-256 private keys 0x11..11 (device) and 0x22..22
(controller)."""

from __future__ import annotations

from casambi_bridge.casambi_crypto import (
    aes128_encrypt,
    aes_cmac,
    auth_digest,
    decrypt_and_verify,
    encrypt_then_mac,
    exchange,
    gateway_proof,
    incoming_nonce,
    outgoing_nonce,
    self_test,
    sha256,
    transport_key,
)

unhex = bytes.fromhex

NONCE = bytes(range(0xA0, 0xB0))
NETKEY = bytes(range(0x30, 0x40))


def assert_hex(expected: str, got: bytes | None) -> None:
    assert got is not None
    assert bytes(got) == unhex(expected)


def transport() -> bytes:
    return transport_key(unhex("ccfc261f58193c98ca4ad4a53bbac6f0ee29bc4d48438090446908622ca79af6"))


def test_aes_fips197_appendix_c1() -> None:
    key = unhex("000102030405060708090a0b0c0d0e0f")
    pt = unhex("00112233445566778899aabbccddeeff")
    assert_hex("69c4e0d86a7b0430d8cdb78070b4c55a", aes128_encrypt(key, pt))


def test_cmac_rfc4493_examples() -> None:
    key = unhex("2b7e151628aed2a6abf7158809cf4f3c")
    msg = unhex(
        "6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e51"
        "30c81c46a35ce411e5fbc1191a0a52eff69f2445df4f9b17ad2b417be66c3710"
    )
    assert_hex("bb1d6929e95937287fa37d129b756746", aes_cmac(key, msg[:0]))
    assert_hex("070a16b46b4d4144f79bdd9dd04a287c", aes_cmac(key, msg[:16]))
    assert_hex("dfa66747de9ae63030ca32611497c827", aes_cmac(key, msg[:40]))
    assert_hex("51f0bebf7e3b9d92fc49741779363cfe", aes_cmac(key, msg[:64]))


def test_sha256_standard_vectors() -> None:
    assert_hex("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", sha256())
    assert_hex("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad", sha256(b"abc"))
    two = b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"
    assert_hex("248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1", sha256(two))


def test_sha256_split_updates_match_one() -> None:
    msg = bytes((i * 7) & 0xFF for i in range(200))
    assert sha256(msg) == sha256(msg[:63], msg[63:64], msg[64:200])


def test_transport_key_from_shared_secret() -> None:
    assert_hex("805b74aa87d8a23bfd03891f0ac13df9", transport())


def test_auth_digest_and_its_encryption_as_packet_one() -> None:
    key = transport()
    digest = auth_digest(NETKEY, NONCE, key)
    assert_hex("0ad17c9e6f51cf39ad089fab14b11a58c6c1a87925b4aa559f3b7819942808c9", digest)

    plain = unhex("0100000004020ad17c9e6f51cf39ad089fab14b11a58c6c1a87925b4aa559f3b7819942808c9")
    cipher = encrypt_then_mac(key, outgoing_nonce(NONCE, 1), plain)
    assert_hex(
        "01000000697b9488d7ce5c53c8cc25ab03f3ab9d3a4620011e9beb65fbb576bb6d11e854"
        "645dfaa4321866ff2bdc7e9201ab762b1d31",
        cipher,
    )


# Our App-form key as sent (test_protocol's vector), the same network and session keys; the
# expected digest is hashlib's over the concatenation.
def test_gateway_proof() -> None:
    ours = unhex(
        "f39c58483add05d5eaba04735760165f469ea757ff5218081b3daa7c97935ad6"
        "8512c9e9fc33c5c307d55bf05567dbfd73e45775133aea2162df7253895e1850"
    )
    proof = gateway_proof(NETKEY, ours, transport())
    assert_hex("089983f961934de85d751147ee06c90398f30c8dd250244220fec56bb3c788b0", proof)


def test_operation_packet_encrypted_with_counter_two() -> None:
    plain = unhex("020000000728010100010c01000080")
    cipher = encrypt_then_mac(transport(), outgoing_nonce(NONCE, 2), plain)
    assert_hex("0200000045a8dba71969963f044fd4d1d7375750e0fc7f34407fa16e389be0", cipher)


def test_incoming_packet_decrypts_with_its_own_header_as_nonce() -> None:
    packet = unhex("070000007db77f81573d157d87547bfa7d8727a7c8ac669a9e6e956fe2")
    body = decrypt_and_verify(transport(), incoming_nonce(NONCE, packet), packet)
    assert body is not None
    assert len(body) > 0
    assert_hex("060c0310c8140210ff", body)


def test_a_tampered_packet_is_refused() -> None:
    key = transport()
    packet = bytearray(unhex("070000007db77f81573d157d87547bfa7d8727a7c8ac669a9e6e956fe2"))
    nonce = incoming_nonce(NONCE, bytes(packet))
    packet[6] ^= 0x01
    assert decrypt_and_verify(key, nonce, bytes(packet)) is None
    packet[6] ^= 0x01
    packet[-1] ^= 0x80
    assert decrypt_and_verify(key, nonce, bytes(packet)) is None


def test_short_inputs_are_refused_not_overrun() -> None:
    key, nonce, buf = bytes(16), bytes(16), bytes(64)
    assert decrypt_and_verify(key, nonce, buf[:19]) is None
    # The firmware refuses 40 bytes for its 8-byte output buffer; here the all-zero MAC refuses it.
    assert decrypt_and_verify(key, nonce, buf[:40]) is None
    assert encrypt_then_mac(key, nonce, buf[:3]) is None
    # The firmware's fourth assertion (10 bytes refused for an 8-byte output buffer) has no Python
    # counterpart: there is no caller-sized output buffer.


def test_round_trip_across_several_ctr_blocks() -> None:
    key = transport()
    plain = bytes(range(70))
    nonce = outgoing_nonce(NONCE, 9)
    cipher = encrypt_then_mac(key, nonce, plain)
    assert cipher is not None
    assert len(cipher) == 86
    body = decrypt_and_verify(key, nonce, cipher)
    assert body is not None
    assert len(body) == 66
    assert body == plain[4:]


# src/ecdh.cpp's boot self-test: fixed keys against casambi-bt's own vector.
def test_ecdh_self_test() -> None:
    assert self_test()


def test_ecdh_exchange_gives_a_fresh_key_on_the_curve() -> None:
    a = exchange(
        unhex("0217e617f0b6443928278f96999e69a23a4f2c152bdf6d6cdf66e5b80282d4ed"),
        unhex("194a7debcb97712d2dda3ca85aa8765a56f45fc758599652f2897c65306e5794"),
    )
    assert a is not None
    assert len(a[0]) == len(a[1]) == len(a[2]) == 32
    b = exchange(a[0], a[1])  # refused unless our point is on the curve
    assert b is not None
    assert a[0] != b[0]


def test_ecdh_refuses_a_point_off_the_curve() -> None:
    x = unhex("0217e617f0b6443928278f96999e69a23a4f2c152bdf6d6cdf66e5b80282d4ed")
    assert exchange(x, bytes(31) + b"\x01") is None
    assert exchange(bytes(32), bytes(32)) is None
