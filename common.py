import hashlib
import json
import secrets

PALOS = ["Oros", "Copas", "Espadas", "Bastos"]
VALORES = [1, 2, 3, 4, 5, 6, 7, 10, 11, 12]

STORE_PACKAGES = {
    "pack_10000": {"points": 10000, "price_label": "10k"},
    "pack_22500": {"points": 22500, "price_label": "20k"},
    "pack_40000": {"points": 40000, "price_label": "30k"},
}

MIN_BET = 1000
DEFAULT_PORT = 8765


def crear_baraja():
    return [(v, p) for p in PALOS for v in VALORES]


def nombre_carta(carta):
    v, p = carta
    nombres = {1: "As", 10: "Sota", 11: "Caballo", 12: "Rey"}
    return f"{nombres.get(v, str(v))} de {p}"


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
    return f"{salt}${digest}"


def verify_password(password, stored_value):
    try:
        salt, expected = stored_value.split("$", 1)
    except ValueError:
        return False
    digest = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
    return secrets.compare_digest(digest, expected)


def encode_message(payload):
    return (json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8")


def decode_message(line):
    return json.loads(line.decode("utf-8").strip())
