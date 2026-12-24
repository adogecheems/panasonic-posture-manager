"""Parse Windows launch options before importing the graphical interface."""
import argparse
import sys

from ...localization import TRANSLATED_CATALOGS


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Open the Windows app and connect to the installed hardware service.'
    )
    parser.add_argument('--background', action='store_true',
                        help='start in the system tray when available (Windows only)')
    parser.add_argument('--language', choices=('en', *TRANSLATED_CATALOGS),
                        help='use this display language for the current launch')
    options = parser.parse_args(argv)
    if options.background and sys.platform != 'win32':
        parser.error('--background requires Windows')
    try:
        from .app import run
    except ModuleNotFoundError as error:
        if error.name and error.name.startswith(('PyQt6', 'qfluentwidgets', 'qframelesswindow')):
            print('The Windows interface requires the packages listed in '
                  'packaging/windows/dependencies/requirements-ui.txt.', file=sys.stderr)
            return 2
        raise
    return run(language=options.language, background=options.background)


if __name__ == '__main__':
    raise SystemExit(main())
