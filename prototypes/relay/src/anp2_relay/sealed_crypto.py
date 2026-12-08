"""E1 cryptography. PyNaCl provides the native libsodium primitives."""

import base64
import hashlib
import hmac
import json
import os

from nacl import bindings as sodium
from nacl.exceptions import CryptoError
from nacl.signing import SigningKey, VerifyKey

BUCKETS = tuple(2**power for power in range(5, 16))
MAX_GENERATION = 2**53 - 1
BASE_POINT = b"\x09" + bytes(31)
PROOF_DOMAIN = b"ANP2 E1 generation proof seed v1"
CEK_DOMAIN = b"ANP2 E1 CEK commitment v1"
OPAQUE = ("generation", "body_nonce", "body_box", "wrap_nonce", "cek_box", "cek_commitment")
ENVELOPE = ("generation", "recipient", "admission_id", "previous_envelope_id", "ephemeral", "nonce", "box", "proof")


def jcs(parts):
    # E1 domain arrays contain only ASCII strings, safe integers and null.
    return json.dumps(parts, separators=(",", ":")).encode("ascii")


def hashed(*parts):
    return hashlib.sha256(jcs(parts)).digest()


def encode_box(raw):
    return base64.b64encode(raw).decode("ascii")


def decode_box(text, sizes):
    if type(text) is not str or len(text) not in {4 * ((n + 2) // 3) for n in sizes}:
        raise ValueError("Invalid box length")
    raw = base64.b64decode(text, validate=True)
    if len(raw) not in sizes or encode_box(raw) != text:
        raise ValueError("Invalid box encoding")
    return raw


def anchor(key):
    return SigningKey(hmac.digest(key, PROOF_DOMAIN, "sha256")).verify_key.encode().hex()


def shared(scalar, peer):
    if len(peer) != 32 or int.from_bytes(peer, "little") >= 2**255 - 19:
        raise ValueError("Invalid peer")
    return sodium.crypto_scalarmult(scalar, peer)


def valid_recipient(agent):
    peer = bytes.fromhex(agent)
    if not sodium.crypto_core_ed25519_is_valid_point(peer):
        return False
    try:
        sodium.crypto_sign_ed25519_pk_to_curve25519(peer)
    except CryptoError:
        return False
    return True


def proof_digest(room, sender, body, created_at):
    return hashed("ANP2 E1 envelope proof v1", room, body["generation"], sender,
                  body["recipient"], body["admission_id"], body["previous_envelope_id"],
                  body["ephemeral"], body["nonce"], body["box"], created_at)


def envelope_key(z, room, sender, body):
    info = jcs(["ANP2 E1 envelope v1", room, body["generation"], sender, body["recipient"],
                body["admission_id"], body["previous_envelope_id"], body["ephemeral"]])
    return hmac.digest(hmac.digest(bytes(32), z, "sha256"), info + b"\x01", "sha256")


def seal_key(key, room, generation, sender, recipient, admission_id, created_at,
             previous=None, *, scalar=None, nonce=None):
    scalar = os.urandom(32) if scalar is None else scalar
    nonce = os.urandom(24) if nonce is None else nonce
    peer = sodium.crypto_sign_ed25519_pk_to_curve25519(bytes.fromhex(recipient))
    body = dict(generation=generation, recipient=recipient, admission_id=admission_id,
                previous_envelope_id=previous, ephemeral=shared(scalar, BASE_POINT).hex(), nonce=nonce.hex())
    box_key = envelope_key(shared(scalar, peer), room, sender, body)
    body["box"] = encode_box(sodium.crypto_secretbox(key, nonce, box_key))
    proof_seed = hmac.digest(key, PROOF_DOMAIN, "sha256")
    body["proof"] = SigningKey(proof_seed).sign(proof_digest(room, sender, body, created_at)).signature.hex()
    return body


def open_key(body, room, sender, created_at, seed, generation_anchor):
    VerifyKey(bytes.fromhex(generation_anchor)).verify(
        proof_digest(room, sender, body, created_at), bytes.fromhex(body["proof"]))
    identity = SigningKey(seed)
    if body["recipient"] != identity.verify_key.encode().hex():
        raise ValueError("Wrong recipient")
    private = identity.to_curve25519_private_key().encode()
    box_key = envelope_key(shared(private, bytes.fromhex(body["ephemeral"])), room, sender, body)
    key = sodium.crypto_secretbox_open(decode_box(body["box"], (48,)), bytes.fromhex(body["nonce"]), box_key)
    if not hmac.compare_digest(anchor(key), generation_anchor):
        raise ValueError("Invalid generation key")
    return key


def valid_text(text):
    return (1 <= len(text.encode("utf-8")) <= 16384
            and not all(c in "\t\n\v\f\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000"
                        or "\u2000" <= c <= "\u200a" for c in text)
            and all(c in "\n\t" or " " <= c < "\x7f" or c > "\x9f" for c in text))


def seal_message(key, generation, text, parent=None, *, cek=None, body_nonce=None, wrap_nonce=None):
    if not valid_text(text):
        raise ValueError("Invalid message")
    parent_bytes = bytes.fromhex(parent) if parent else None
    if parent_bytes is not None and len(parent_bytes) != 32:
        raise ValueError("Invalid reply")
    unpadded = (b"\x01" + parent_bytes if parent_bytes is not None else b"\x00") + text.encode("utf-8")
    bucket = next(n for n in BUCKETS if n > len(unpadded))
    padded = (unpadded + b"\x80").ljust(bucket, b"\x00")
    cek = os.urandom(32) if cek is None else cek
    body_nonce = os.urandom(24) if body_nonce is None else body_nonce
    wrap_nonce = os.urandom(24) if wrap_nonce is None else wrap_nonce
    return dict(generation=generation, body_nonce=body_nonce.hex(),
                body_box=encode_box(sodium.crypto_secretbox(padded, body_nonce, cek)),
                wrap_nonce=wrap_nonce.hex(), cek_box=encode_box(sodium.crypto_secretbox(cek, wrap_nonce, key)),
                cek_commitment=hmac.digest(cek, CEK_DOMAIN, "sha256").hex()), cek


def open_body(body, cek):
    if (type(body) is not dict or body.keys() != set(OPAQUE)
            or type(body["generation"]) is not int or not 1 <= body["generation"] <= MAX_GENERATION):
        raise ValueError("Invalid message shape")
    if len(cek) != 32 or not hmac.compare_digest(
            body["cek_commitment"], hmac.digest(cek, CEK_DOMAIN, "sha256").hex()):
        raise ValueError("Invalid message key")
    box = decode_box(body["body_box"], tuple(n + 16 for n in BUCKETS))
    padded = sodium.crypto_secretbox_open(box, bytes.fromhex(body["body_nonce"]), cek)
    marked = padded.rstrip(b"\x00")
    if not marked.endswith(b"\x80") or len(marked) < 3 or next(n for n in BUCKETS if n >= len(marked)) != len(padded):
        raise ValueError("Invalid padding")
    flag = marked[0]
    if flag not in (0, 1) or (flag == 1 and len(marked) < 35):
        raise ValueError("Invalid reply")
    start = 33 if flag else 1
    text = marked[start:-1].decode("utf-8")
    if not valid_text(text):
        raise ValueError("Invalid text")
    return {"text": text, "reply_to": marked[1:33].hex() if flag else None}


def open_message(body, key):
    cek = sodium.crypto_secretbox_open(decode_box(body["cek_box"], (48,)), bytes.fromhex(body["wrap_nonce"]), key)
    return open_body(body, cek), cek
