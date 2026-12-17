import random
import re
import string

from opi.core.cluster_config import is_reserved_project_name
from opi.core.config import settings
from opi.utils.patterns import NEW_PROJECT_NAME, PROJECT_NAME, PROJECT_NAME_MAX_LENGTH

#: What an entrance is told when the project name cannot be one.
INVALID_PROJECT_NAME = (
    "Invalid project name format. Must start with lowercase letter, "
    f"then lowercase letters a-z, numbers 0-9, dash -, maximum {PROJECT_NAME_MAX_LENGTH} characters"
)

#: The same for a name that is being introduced, which carries the two extra rules.
INVALID_NEW_PROJECT_NAME = f"{INVALID_PROJECT_NAME}, no double dash and not ending on a dash"

#: The message for a reserved project name, so the wizard, the API and git all give the
#: same sentence. See is_reserved_project_name in opi.core.cluster_config.
RESERVED_PROJECT_NAME_MESSAGE = (
    "Projectnaam '{name}' is niet beschikbaar: de namespace van dit project zou samenvallen "
    "met een namespace van het platform zelf. Kies een andere naam."
)


def generate_project_name(display_name: str) -> tuple[str, str]:
    """Build a technical project name from a display name, and return it with that name.

    Rules:
    - several words: the first letter of each word
    - one word: its first 4 to 5 characters
    - always a dash plus 3 random characters (a-z, 0-9)
    - always lowercase, starting on a letter, at most ``PROJECT_NAME_MAX_LENGTH`` characters

    Examples:
        "My New Application" -> "mna-x7k"
        "WebShop" -> "webs-a9z"
        "API Gateway Service" -> "ags-m2n"
    """
    if not display_name or not display_name.strip():
        raise ValueError("Display name cannot be empty")

    display_name = display_name.strip()

    cleaned = re.sub(r"[^a-zA-Z0-9\s]", "", display_name)

    words = [word for word in cleaned.split() if word]

    if not words:
        raise ValueError("Display name must contain at least one word with letters or numbers")

    if len(words) > 1:
        base = "".join(word[0].lower() for word in words if word)
        if len(base) < 2:
            base = words[0][:4].lower()
    else:
        word = words[0]
        base = word[:5].lower() if len(word) >= 5 else word[:4].lower()

    if settings.FIXED_PROJECT_POSTFIX:
        postfix = settings.FIXED_PROJECT_POSTFIX
    else:
        postfix = "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(3))  # noqa: S311  # a postfix for readability, with no security value

    technical_name = f"{base}-{postfix}"

    if not technical_name[0].isalpha():
        technical_name = random.choice(string.ascii_lowercase) + technical_name[1:]  # noqa: S311  # a letter to meet the name shape, with no security value

    if len(technical_name) > PROJECT_NAME_MAX_LENGTH:
        available_chars = PROJECT_NAME_MAX_LENGTH - len(postfix) - 1
        technical_name = f"{base[:available_chars]}-{postfix}"

    return technical_name, display_name


def validate_project_name(name: str) -> bool:
    """Whether this is a name a project may carry: the one rule, read by every entrance."""
    if not name:
        return False
    if len(name) > PROJECT_NAME_MAX_LENGTH:
        return False
    return re.match(PROJECT_NAME, name) is not None


def invalid_new_project_name(name: str) -> str | None:
    """Why this name cannot be given to a NEW project, or None when it can.

    Stricter than :func:`validate_project_name`, which judges the name a project already
    carries: a name that is being introduced also has to be a DNS label once the cluster
    prefix is in front of it, and may not be a namespace of the platform itself.
    """
    if not name or len(name) > PROJECT_NAME_MAX_LENGTH or re.match(NEW_PROJECT_NAME, name) is None:
        return INVALID_NEW_PROJECT_NAME
    if is_reserved_project_name(name):
        return RESERVED_PROJECT_NAME_MESSAGE.format(name=name)
    return None


def ensure_unique_project_name(display_name: str, existing_names: set[str] | None = None) -> tuple[str, str]:
    """Build a project name that is none of ``existing_names``, and return it with the name.

    Raises:
        ValueError: when no unique name came out after the regenerations and the numbered
            fallback.
    """
    if existing_names is None:
        existing_names = set()

    max_attempts = 10
    for _attempt in range(max_attempts):
        technical_name, display = generate_project_name(display_name)

        if technical_name not in existing_names and invalid_new_project_name(technical_name) is None:
            return technical_name, display

    # No unique name out of the regenerations: number the last character instead.
    base_technical, display = generate_project_name(display_name)
    for i in range(1, 100):
        technical_name = f"{base_technical[:-1]}{i % 10}"
        if technical_name not in existing_names and invalid_new_project_name(technical_name) is None:
            return technical_name, display

    raise ValueError(f"Could not generate unique project name for '{display_name}' after {max_attempts} attempts")
