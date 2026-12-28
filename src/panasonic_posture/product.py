"""Shared project identity, repository and user-facing application name."""

# Repository, package, executable and protocol identifiers keep this value.
PROJECT_NAME = 'panasonic-posture-manager'
AUTHOR_NAME = 'adogecheems'
GITHUB_REPOSITORY = f'{AUTHOR_NAME}/{PROJECT_NAME}'
GITHUB_URL = f'https://github.com/{GITHUB_REPOSITORY}'
GITHUB_LABEL = GITHUB_URL.removeprefix('https://')

# Every user-visible application-name label uses this source string.
APPLICATION_DISPLAY_NAME = 'Panasonic 2-in-1 Tablet Posture Management Tool'

__all__ = [
    'APPLICATION_DISPLAY_NAME', 'AUTHOR_NAME', 'GITHUB_LABEL',
    'GITHUB_REPOSITORY', 'GITHUB_URL', 'PROJECT_NAME',
]
