import hashlib


def secret_hash(secret: str) -> str:
    """Hash an API key or device credential for storage.

    A plain fast hash is enough because these are 256-bit random tokens, which
    can't be guessed. A password would need a slow, salted hash instead.
    """
    return hashlib.sha256(secret.encode()).hexdigest()
