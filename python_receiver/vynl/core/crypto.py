"""VYNL v0.14 cryptographic primitives (stdlib only; contract §2.2-§2.3).

Nothing here logs. Callers must never log keys, ``Z``, private exponents,
bearer tokens or the SAS; :func:`fingerprint` is the only key-derived value
that may be shown.
"""
import hashlib
import hmac
import secrets

P_HEX = (
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A08798E3404DD"
    "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
    "83655D23DCA3AD961C62F356208552BB9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
    "15728E5A8AACAA68FFFFFFFFFFFFFFFF")
DH_P = int(P_HEX, 16)  # RFC 3526 group 14
DH_G = 2
DH_BYTES = 256

LABEL_COMMIT = b"VYNL-pair-commit-v1"
LABEL_TH = b"VYNL-pair-v1"
LABEL_SAS = b"VYNL-pair-sas-v1"
LABEL_KEY = b"VYNL-pair-key-v1"
LABEL_CONFIRM_R = b"VYNL-pair-confirm-receiver-v1"
LABEL_CONFIRM_D = b"VYNL-pair-confirm-device-v1"
LABEL_UDP = b"VYNL-udp-v1"
LABEL_AUDIO = b"VYNL-audio-v1"
LABEL_BEARER = b"VYNL-http-bearer-v1"


def sha256(*parts):
    return hashlib.sha256(b"".join(parts)).digest()


def hmac_sha256(key, *parts):
    return hmac.new(key, b"".join(parts), hashlib.sha256).digest()


def hkdf_sha256(ikm, salt, info, length=32):
    """RFC 5869 HKDF-SHA256 (extract + expand)."""
    prk = hmac_sha256(salt, ikm)
    out = b""
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac_sha256(prk, block, info, bytes([counter]))
        out += block
        counter += 1
    return out[:length]


def int_to_bytes(value):
    return value.to_bytes(DH_BYTES, "big")


def dh_private():
    """32 random bytes interpreted big endian (256-bit short exponent)."""
    return int.from_bytes(secrets.token_bytes(32), "big")


def dh_public(private):
    return pow(DH_G, private, DH_P)


def dh_check_public(value):
    """Contract: reject peer public Y unless 1 < Y < p-1."""
    return isinstance(value, int) and 1 < value < DH_P - 1


def dh_shared(peer_public, private):
    if not dh_check_public(peer_public):
        raise ValueError("bad DH public value")
    return int_to_bytes(pow(peer_public, private, DH_P))


def pair_commit(nd, y_d, y_r):
    return hmac_sha256(nd, LABEL_COMMIT, int_to_bytes(y_d), int_to_bytes(y_r))


def pair_transcript(device_id, receiver_id, y_r, y_d, nr, nd):
    return sha256(LABEL_TH, device_id, receiver_id, int_to_bytes(y_r), int_to_bytes(y_d), nr, nd)


def pair_sas(th):
    return int.from_bytes(sha256(LABEL_SAS, th)[:4], "big") % 1000000


def pair_key(z, nr, nd, th):
    return hkdf_sha256(z, nr + nd, LABEL_KEY + th)


def confirm_receiver(key, th):
    return hmac_sha256(key, LABEL_CONFIRM_R, th)


def confirm_device(key, th):
    return hmac_sha256(key, LABEL_CONFIRM_D, th)


def derive_udp_key(key):
    return hmac_sha256(key, LABEL_UDP)


def derive_audio_key(key):
    return hmac_sha256(key, LABEL_AUDIO)


def derive_bearer(key):
    return hmac_sha256(key, LABEL_BEARER).hex()


def fingerprint(key):
    return hashlib.sha256(key).hexdigest()[:16]


def compare(a, b):
    return hmac.compare_digest(a, b)
