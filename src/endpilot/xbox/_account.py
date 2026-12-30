"""Select the renewable account data independently of platform storage and login."""

import json


class XboxAccountCacheError(RuntimeError):
    """The local Microsoft account cache could not be accessed safely."""


_AUTHORITY_HOST = "login.microsoftonline.com"
_CACHE_FIELDS = {
    "Account": ("home_account_id", "environment", "realm", "authority_type"),
    "AccessToken": (
        "credential_type", "home_account_id", "environment", "client_id", "realm", "target", "secret",
        "token_type", "cached_at", "expires_on", "extended_expires_on", "refresh_on",
    ),
    "RefreshToken": (
        "credential_type", "home_account_id", "environment", "client_id", "target", "secret",
        "last_modification_time",
    ),
}
_REQUIRED_CACHE_FIELDS = {
    "Account": {"realm", "authority_type"},
    "AccessToken": {"secret", "realm", "target", "expires_on"},
    "RefreshToken": {"secret"},
}


def _selected_cache(serialized: str, client_id: str, account_id: str) -> str:
    """Keep the MSAL fields used to renew only the selected account for this app."""
    try:
        state = json.loads(serialized)
        selected = {}
        for kind, fields in _CACHE_FIELDS.items():
            entries = {}
            for key, entry in state.get(kind, {}).items():
                if entry.get("home_account_id") != account_id or entry.get("environment") != _AUTHORITY_HOST:
                    continue
                if kind != "Account" and entry.get("client_id") != client_id:
                    continue
                known = {field: entry[field] for field in fields if isinstance(entry.get(field), str)}
                if not _REQUIRED_CACHE_FIELDS[kind].issubset(known):
                    raise ValueError
                for timestamp in ("expires_on", "refresh_on", "last_modification_time"):
                    if timestamp in known:
                        int(known[timestamp])
                entries[key] = known
            if entries:
                selected[kind] = entries
        return json.dumps(selected)
    except (AttributeError, TypeError, ValueError, RecursionError):
        raise XboxAccountCacheError("Xbox account cache is invalid") from None
