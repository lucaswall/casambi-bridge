"""The Evolution transport's cryptography, pinned by tests/test_crypto.py against vectors from
casambi-bt's own code. Curve coordinates are big-endian here; casambi_protocol converts."""

from __future__ import annotations

import hashlib
import hmac

from cryptography.hazmat.primitives import cmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAC_LEN = 16
HEADER_LEN = 4  # the packet counter, sent in clear and covered by the MAC


def aes128_encrypt(key: bytes, block: bytes) -> bytes:
    enc = Cipher(algorithms.AES128(bytes(key)), modes.ECB()).encryptor()
    return enc.update(bytes(block[:16])) + enc.finalize()


def aes_cmac(key: bytes, msg: bytes) -> bytes:
    """AES-CMAC (RFC 4493) over a whole buffer."""
    c = cmac.CMAC(algorithms.AES128(bytes(key)))
    c.update(bytes(msg))
    return c.finalize()


def sha256(*parts: bytes) -> bytes:
    h = hashlib.sha256()
    for part in parts:
        h.update(part)
    return h.digest()


def transport_key(shared_be: bytes) -> bytes:
    """The shared X coordinate (big-endian) reversed, hashed, the hash's halves XORed together."""
    d = sha256(bytes(shared_be[31::-1]))
    return bytes(a ^ b for a, b in zip(d[:16], d[16:], strict=True))


def auth_digest(network_key: bytes, nonce: bytes, transport: bytes) -> bytes:
    return sha256(network_key, nonce[:16], transport[:16])


def gateway_proof(network_key: bytes, our_key_le: bytes, transport: bytes) -> bytes:
    """What the auth answer carries after the role, as the official app 3.21.1 checks it: SHA-256 of
    network key ‖ our key as sent (x, y, little-endian) ‖ session key; needs the network key."""
    return sha256(network_key, our_key_le[:64], transport[:16])


# The two directions build their nonces differently, and mixing them up fails every MAC.
def outgoing_nonce(device_nonce: bytes, counter: int) -> bytes:
    """The device's nonce with bytes 4..7 replaced by our counter, little-endian."""
    return bytes(device_nonce[:4]) + (counter & 0xFFFFFFFF).to_bytes(4, "little") + bytes(device_nonce[8:16])


def incoming_nonce(device_nonce: bytes, header: bytes) -> bytes:
    """The packet's own 4 header bytes, then bytes 4..15 of the device's nonce."""
    return bytes(header[:4]) + bytes(device_nonce[4:16])


def ctr_xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    """CTR, block counter from 0 little-endian in nonce bytes 12..15; the library's CTR counts big-endian."""
    head = bytes(nonce[:12])
    blocks = b"".join(head + (n & 0xFFFFFFFF).to_bytes(4, "little") for n in range((len(data) + 15) // 16))
    enc = Cipher(algorithms.AES128(bytes(key)), modes.ECB()).encryptor()
    stream = enc.update(blocks) + enc.finalize()
    return bytes(a ^ b for a, b in zip(data, stream, strict=False))


def encrypt_then_mac(key: bytes, nonce: bytes, packet: bytes) -> bytes | None:
    """header ‖ CTR(body) ‖ CMAC(everything before it). None for a packet shorter than its header."""
    if len(packet) < HEADER_LEN:
        return None
    sealed = bytes(packet[:HEADER_LEN]) + ctr_xor(key, nonce, packet[HEADER_LEN:])
    return sealed + aes_cmac(key, sealed)


def decrypt_and_verify(key: bytes, nonce: bytes, packet: bytes) -> bytes | None:
    """The decrypted body (no header) once the MAC over header and ciphertext matches, else None."""
    if len(packet) < HEADER_LEN + MAC_LEN:
        return None
    signed_len = len(packet) - MAC_LEN
    if not hmac.compare_digest(aes_cmac(key, packet[:signed_len]), bytes(packet[signed_len:])):
        return None
    return ctr_xor(key, nonce, packet[HEADER_LEN:signed_len])


def _run(fixed_d: bytes | None, peer_x: bytes, peer_y: bytes) -> tuple[bytes, bytes, bytes] | None:
    curve = ec.SECP256R1()
    try:
        # Refuses a point off the curve or a coordinate outside the field, as mbedtls_ecp_check_pubkey.
        peer = ec.EllipticCurvePublicKey.from_encoded_point(curve, b"\x04" + bytes(peer_x) + bytes(peer_y))
        if fixed_d is None:
            d = ec.generate_private_key(curve)
        else:
            d = ec.derive_private_key(int.from_bytes(fixed_d, "big"), curve)
        shared = d.exchange(ec.ECDH(), peer)
    except ValueError:
        return None
    ours = d.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return ours[1:33], ours[33:65], shared


def exchange(peer_x: bytes, peer_y: bytes) -> tuple[bytes, bytes, bytes] | None:
    """A fresh P-256 key pair and the shared X coordinate: (our_x, our_y, shared), all big-endian.
    None if the peer's point is not on the curve."""
    return _run(None, peer_x, peer_y)


# Device private key 0x11..11 gives this public point; ours is 0x22..22 (casambi-bt's own vector).
# Grouped in words: bytes.fromhex skips the spaces, and no run reads as a pasted key.
_PEER_X = bytes.fromhex("0217e617 f0b64439 28278f96 999e69a2 3a4f2c15 2bdf6d6c df66e5b8 0282d4ed")
_PEER_Y = bytes.fromhex("194a7deb cb97712d 2dda3ca8 5aa8765a 56f45fc7 58599652 f2897c65 306e5794")
_OUR_X = bytes.fromhex("d65a9397 7caa3d1b 081852ff 57a79e46 5f166057 7304baea d505dd3a 48589cf3")
_SHARED = bytes.fromhex("ccfc261f 58193c98 ca4ad4a5 3bbac6f0 ee29bc4d 48438090 44690862 2ca79af6")


def self_test() -> bool:
    """Fixed keys against casambi-bt's own vector."""
    r = _run(b"\x22" * 32, _PEER_X, _PEER_Y)
    return r is not None and r[0] == _OUR_X and r[2] == _SHARED
