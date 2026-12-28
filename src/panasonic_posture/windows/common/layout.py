"""Windows bundle layout shared by the installer and runtime."""
from pathlib import Path

# Check for missing files even if the profile directory itself is incomplete.
# Additional profiles are discovered independently of these installation checks.
REQUIRED_PROFILE_FILES = (
    'data/profiles/cfqv8.json',
    'data/profiles/cfqv9.json',
    'data/profiles/cfqv1.json',
)


def distribution_root(module_file: str | Path) -> Path:
    """Return the root above either ``src`` or the installed ``app`` tree."""
    path = Path(module_file).resolve()
    try:
        app_root = path.parents[3]
        platform_root = path.parents[1]
        package_root = path.parents[2]
        root = path.parents[4]
    except IndexError as error:
        raise ValueError('Windows module path is outside the product layout') from error
    if (
        app_root.name.casefold() not in {'app', 'src'}
        or platform_root.name.casefold() != 'windows'
        or package_root.name.casefold() != 'panasonic_posture'
    ):
        raise ValueError('Windows module path is outside the product layout')
    return root


__all__ = ['REQUIRED_PROFILE_FILES', 'distribution_root']
