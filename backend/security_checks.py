"""Startup checks for settings that make a deployment insecure."""

_PLACEHOLDER_MARKERS = ("change-me", "changeme", "example", "your-secret", "xxxx")
_MIN_SECRET_LENGTH = 32


def _looks_like_placeholder(value: str) -> bool:
    lowered = (value or "").lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def check_settings(s) -> tuple[list[str], list[str]]:
    """Return ``(errors, warnings)`` for the settings *s*.

    Errors are problems that must stop a production start (a guessable signing secret lets
    anyone forge login tokens); warnings are risky choices worth flagging in the log.
    """
    errors: list[str] = []
    warnings: list[str] = []
    production = str(getattr(s, "app_env", "")).lower() == "production"

    for name in ("app_secret_key", "jwt_secret_key"):
        value = str(getattr(s, name, "") or "")
        if _looks_like_placeholder(value):
            errors.append(f"{name.upper()} is still a placeholder value; generate a random one (openssl rand -hex 32)")
        elif len(value) < _MIN_SECRET_LENGTH:
            errors.append(f"{name.upper()} is shorter than {_MIN_SECRET_LENGTH} characters")
    encryption_key = str(getattr(s, "encryption_key", "") or "")
    if _looks_like_placeholder(encryption_key):
        errors.append("ENCRYPTION_KEY is still a placeholder value; generate a random one")

    if not production:
        # Weak secrets are tolerated for local development; they only stop a production start.
        return [], warnings + [f"(development) {e}" for e in errors]

    if not getattr(s, "cookie_secure", False):
        warnings.append("COOKIE_SECURE is false: login cookies are sent over plain HTTP. Serve over HTTPS and set it to true.")
    if getattr(s, "app_debug", False):
        warnings.append("APP_DEBUG is on in production")
    if getattr(s, "single_org_mode", False) and not getattr(s, "sso_only", False) \
            and not getattr(s, "allowed_email_domains", None):
        warnings.append(
            "SINGLE_ORG_MODE is on and anyone who can reach the app can register and join the organization. "
            "Set ALLOWED_EMAIL_DOMAINS, or SSO_ONLY=true, to restrict who can sign up."
        )
    if getattr(s, "members_can_edit", False):
        warnings.append("MEMBERS_CAN_EDIT is on: every member, not only admins, can change schedules and run publishes")
    return errors, warnings
