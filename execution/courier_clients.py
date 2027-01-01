"""
Courier API clients by code. ExpoExpress runs the same courier platform as
Filex (identical endpoints and payloads), so both use FilexClient with their
own base URL and credentials. One cached client per courier keeps its token.

Env per courier (prefix FILEX_ / EXPO_): USERNAME, PASSWORD, ACCOUNT_NUMBER,
and optionally API_BASE to override the default base URL.
"""
import os

from filex_client import FilexClient

_CONFIG = {
    "filex": {
        "label": "Filex",
        "env": "FILEX",
        "base": "https://filex-shipperapi.dispatchex.com",
    },
    "expo": {
        "label": "Expo",
        "env": "EXPO",
        "base": "https://Shipperapi.expoexpress.ae",
        # Two copies of each label per A4 page; the team prints one per page (2027-01-01).
        "top_copy_only": True,
    },
}

_clients: dict[str, FilexClient] = {}


def label(code: str) -> str:
    """The name the team sees ("Filex", "Expo"); unknown codes come back as-is."""
    return _CONFIG.get(code, {}).get("label", code)


def codes() -> list[str]:
    return list(_CONFIG)


def get_client(code: str) -> FilexClient:
    """The cached API client for a courier code. Unknown codes raise ValueError."""
    if code not in _CONFIG:
        raise ValueError(f"unknown courier: {code}")
    if code not in _clients:
        cfg, p = _CONFIG[code], _CONFIG[code]["env"]
        _clients[code] = FilexClient(
            os.getenv(f"{p}_USERNAME"),
            os.getenv(f"{p}_PASSWORD"),
            os.getenv(f"{p}_ACCOUNT_NUMBER"),
            os.getenv(f"{p}_API_BASE", cfg["base"]),
            top_copy_only=cfg.get("top_copy_only", False),
        )
    return _clients[code]


def configured(code: str) -> bool:
    """True when the courier's username, password and account number are all set."""
    p = _CONFIG.get(code, {}).get("env")
    return bool(p and os.getenv(f"{p}_USERNAME") and os.getenv(f"{p}_PASSWORD") and os.getenv(f"{p}_ACCOUNT_NUMBER"))
