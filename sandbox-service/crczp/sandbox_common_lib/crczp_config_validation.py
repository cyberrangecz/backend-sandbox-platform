"""Validation helpers for CrczpConfiguration attributes."""

from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_ipv4_address

ALLOWED_SCHEMES = ['http', 'https']

# Netbird's setup-key `expires_in` accepts 1 to 365 days, in seconds.
NETBIRD_KEY_EXPIRY_MIN_SECONDS = 86400
NETBIRD_KEY_EXPIRY_MAX_SECONDS = 31536000


def _model_name(obj: object) -> str:
    """The name of a config class, given the class or one of its instances."""
    return obj.__name__ if isinstance(obj, type) else type(obj).__name__


def validate_git_rest_url(obj: object, git_rest_server: str) -> bool:
    """Validate that the git REST server URL uses an allowed scheme."""
    validate = URLValidator(schemes=ALLOWED_SCHEMES)

    try:
        validate(git_rest_server)
    except ValidationError:
        _msg = 'Cannot set {}.git_providers server to "{}". Invalid URL. Allowed schemes are: {}.'
        raise ValueError(_msg.format(_model_name(obj), git_rest_server, ALLOWED_SCHEMES)) from None

    return True


def normalize_git_providers(obj: object, git_providers: dict[str, str]) -> dict[str, str]:
    """
    Validate the git_providers keys and return them as `scheme://host/[path/]`.

    A key's path names the organization or group its token belongs to. Hosts are
    lowercased, paths keep their case: git compares them the same way.
    """
    normalized: dict[str, str] = {}
    for provider_url, token in git_providers.items():
        parts = urlsplit(provider_url)
        if (
            parts.scheme not in ALLOWED_SCHEMES
            or not parts.hostname
            or '@' in parts.netloc
            or parts.query
            or parts.fragment
        ):
            _msg = (
                'Cannot set {}.git_providers server to "{}". Expected a URL such as '
                'https://github.com/ or https://github.com/<organization>/, without '
                'credentials, query or fragment. Allowed schemes are: {}.'
            )
            raise ValueError(_msg.format(_model_name(obj), provider_url, ALLOWED_SCHEMES))
        path = parts.path.strip('/')
        key = f'{parts.scheme}://{parts.netloc.lower()}/' + (f'{path}/' if path else '')
        if key in normalized:
            _msg = 'Cannot set {}.git_providers: "{}" is listed more than once.'
            raise ValueError(_msg.format(_model_name(obj), key))
        normalized[key] = token
    return normalized


def validate_head_ip(obj: object, head_ip: str) -> bool:
    """Validate that the head IP is a valid IPv4 address."""
    try:
        validate_ipv4_address(head_ip)
    except ValidationError:
        _msg = 'Cannot set {}.head_ip to "{}". Invalid IP address.'
        raise ValueError(_msg.format(_model_name(obj), head_ip)) from None

    return True


def validate_netbird_key_expiry(obj: object, key_expiry_seconds: int) -> bool:
    """Validate that the Netbird setup-key expiry is within Netbird's accepted range."""
    if not NETBIRD_KEY_EXPIRY_MIN_SECONDS <= key_expiry_seconds <= NETBIRD_KEY_EXPIRY_MAX_SECONDS:
        _msg = (
            'Cannot set {}.key_expiry_seconds to {}. Netbird requires a value between '
            '{} and {} seconds ({} to {} days).'
        )
        raise ValueError(
            _msg.format(
                _model_name(obj),
                key_expiry_seconds,
                NETBIRD_KEY_EXPIRY_MIN_SECONDS,
                NETBIRD_KEY_EXPIRY_MAX_SECONDS,
                NETBIRD_KEY_EXPIRY_MIN_SECONDS // 86400,
                NETBIRD_KEY_EXPIRY_MAX_SECONDS // 86400,
            )
        )

    return True


def validate_trainee_cleanup_max_age_hours(obj: object, max_age_hours: int) -> bool:
    """Validate that trainee sandboxes are kept for at least an hour before the cleanup."""
    if max_age_hours < 1:
        _msg = 'Cannot set {}.max_age_hours to {}. It must be at least 1 hour.'
        raise ValueError(_msg.format(_model_name(obj), max_age_hours))

    return True


def validate_lost_job_observer_grace_seconds(obj: object, grace_seconds: int) -> bool:
    """Validate that a dead job is given a positive time to be collected by RQ."""
    if grace_seconds < 1:
        _msg = 'Cannot set {}.grace_seconds to {}. It must be at least 1 second.'
        raise ValueError(_msg.format(_model_name(obj), grace_seconds))

    return True


def validate_netbird_teardown_budget_seconds(obj: object, budget_seconds: int) -> bool:
    """Validate that the Netbird teardown of a sandbox is given a positive time budget."""
    if budget_seconds < 1:
        _msg = 'Cannot set {}.teardown_budget_seconds to {}. It must be at least 1 second.'
        raise ValueError(_msg.format(_model_name(obj), budget_seconds))

    return True
