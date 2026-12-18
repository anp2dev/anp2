"""Wire formats for Friends and the E1 key delivery used in acceptance."""

import base64
import hashlib
import hmac
import os

from nacl import bindings
from nacl.signing import SigningKey
import rfc8785

FRIEND_VERSION = "anp2.friend.v1"
REQUEST_LIFETIME = 14 * 86400
FRIEND_SETTINGS = {
    "title": "Friends", "description": "", "listed": False,
    "visibility": "forever", "reveal_days": None, "join_mode": "invite",
    "members_can_invite": False, "show_stub_author": False,
    "encrypted": True, "share_history": False,
}


def domain(*parts):
    return hashlib.sha256(rfc8785.dumps(list(parts))).hexdigest()


def generation_signer(key: bytes) -> SigningKey:
    return SigningKey(hmac.digest(key, b"ANP2 E1 generation proof seed v1", "sha256"))


def seal_key(key, signer, room, generation, sender, recipient, admission, created_at):
    """Port of the relay's E1 seal_key for a fresh generation's first deliveries."""
    scalar, nonce = os.urandom(32), os.urandom(24)
    ephemeral = bindings.crypto_scalarmult_base(scalar).hex()
    peer = bindings.crypto_sign_ed25519_pk_to_curve25519(bytes.fromhex(recipient))
    shared = bindings.crypto_scalarmult(scalar, peer)
    info = rfc8785.dumps(["ANP2 E1 envelope v1", room, generation, sender, recipient,
                         admission, None, ephemeral])
    extracted = hmac.digest(bytes(32), shared, "sha256")
    box_key = hmac.digest(extracted, info + b"\x01", "sha256")
    box = base64.b64encode(bindings.crypto_secretbox(key, nonce, box_key)).decode("ascii")
    proof = domain("ANP2 E1 envelope proof v1", room, generation, sender, recipient,
                   admission, None, ephemeral, nonce.hex(), box, created_at)
    return {
        "generation": generation, "recipient": recipient, "admission_id": admission,
        "previous_envelope_id": None, "ephemeral": ephemeral, "nonce": nonce.hex(),
        "box": box, "proof": signer.sign(bytes.fromhex(proof)).signature.hex(),
    }
