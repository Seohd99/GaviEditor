"""Program entry: hand the launch to the running gaviEditor, or become it.

Only Qt and the small instance module load before the decision, so a launch
that is forwarded exits without importing the editor itself.
"""

import os
import sys
from dataclasses import dataclass

NEW_WINDOW_FLAG = "--new-window"
NEW_INSTANCE_FLAG = "--new-instance"


@dataclass(frozen=True)
class LaunchOptions:
    paths: tuple = ()
    new_window: bool = False
    new_instance: bool = False


def parse_arguments(args):
    """Split launcher flags from file paths; ``--`` ends flag parsing."""
    paths = []
    new_window = new_instance = False
    flags_done = False
    for arg in args:
        if not flags_done and arg == "--":
            flags_done = True
        elif not flags_done and arg == NEW_WINDOW_FLAG:
            new_window = True
        elif not flags_done and arg == NEW_INSTANCE_FLAG:
            new_instance = True
        else:
            paths.append(arg)
    return LaunchOptions(tuple(paths), new_window, new_instance)


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    options = parse_arguments(argv[1:])
    # Forwarded paths are opened by a process with another working directory.
    paths = tuple(os.path.abspath(path) for path in options.paths)
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(argv)
    primary = None
    if not options.new_instance:
        from .paths import runtime_dir
        from .single_instance import OpenRequest, claim_or_forward

        # A launch without files asks for a new window, like starting the program again.
        election = claim_or_forward(runtime_dir(), OpenRequest(paths, options.new_window or not paths))
        if election.forwarded:
            return 0
        primary = election.primary
    from . import app as editor

    return editor.run(app, paths, primary=primary)
