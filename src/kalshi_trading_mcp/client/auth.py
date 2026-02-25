"""Kalshi API Authentication using RSA signatures."""
import base64
import datetime
from pathlib import Path
from cryptography.hazmat.primitives import serialization, hashes
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.asymmetric import padding


class KalshiAuth:
    """Handles RSA signature authentication for Kalshi API requests."""

    def __init__(self, api_key_id: str, private_key_path: str):
        """
        Initialize authentication handler.

        Args:
            api_key_id: Your Kalshi API key ID
            private_key_path: Path to your RSA private key PEM file
        """
        self.api_key_id = api_key_id
        self.private_key = self._load_private_key(private_key_path)

    def _load_private_key(self, path: str):
        """Load RSA private key from PEM file."""
        key_path = Path(path)
        if not key_path.exists():
            raise FileNotFoundError(f"Private key not found: {path}")

        with open(key_path, 'rb') as f:
            return serialization.load_pem_private_key(
                f.read(),
                password=None,
                backend=default_backend()
            )

    def get_headers(self, method: str, path: str) -> dict:
        """
        Generate signed authentication headers for an API request.

        Args:
            method: HTTP method (GET, POST, DELETE)
            path: API path (e.g., /trade-api/v2/portfolio/balance)

        Returns:
            Dictionary of headers including signature
        """
        timestamp = str(int(datetime.datetime.now().timestamp() * 1000))

        # Sign path without query string
        sign_path = path.split('?')[0]
        message = f"{timestamp}{method}{sign_path}".encode('utf-8')

        signature = self.private_key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH
            ),
            hashes.SHA256()
        )

        return {
            'KALSHI-ACCESS-KEY': self.api_key_id,
            'KALSHI-ACCESS-TIMESTAMP': timestamp,
            'KALSHI-ACCESS-SIGNATURE': base64.b64encode(signature).decode('utf-8'),
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        }
