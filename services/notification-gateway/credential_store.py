import base64
import json

from cryptography.fernet import Fernet, InvalidToken


CIPHERTEXT_PREFIX = "fernet$"


class DestinationCredentialCipher:
    def __init__(self, configured_keys: str):
        keys = [key.strip() for key in configured_keys.split(",") if key.strip()]
        if not keys:
            raise RuntimeError(
                "CREDENTIAL_ENCRYPTION_KEYS is required for notification "
                "destinations"
            )
        try:
            self._fernets = [Fernet(key.encode()) for key in keys]
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                "CREDENTIAL_ENCRYPTION_KEYS contains an invalid Fernet key"
            ) from exc

    def encrypt(self, configuration: dict[str, object]) -> str:
        payload = json.dumps(
            configuration,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        token = self._fernets[0].encrypt(payload).decode()
        return f"{CIPHERTEXT_PREFIX}{token}"

    def decrypt(self, stored_value: str) -> dict[str, object]:
        if not stored_value.startswith(CIPHERTEXT_PREFIX):
            raise RuntimeError("Destination secret is not encrypted")
        token = stored_value[len(CIPHERTEXT_PREFIX):].encode()
        for fernet in self._fernets:
            try:
                payload = fernet.decrypt(token)
                value = json.loads(payload)
            except (InvalidToken, ValueError, json.JSONDecodeError):
                continue
            if isinstance(value, dict):
                return value
        raise RuntimeError("Unable to decrypt destination secret")


def generate_test_key() -> str:
    return base64.urlsafe_b64encode(b"0" * 32).decode()
