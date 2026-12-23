"""Entry point for the standalone module and its installed zipapp."""

import sys


def entry():
    # Project hooks also run on ordinary chat, tool invocations and Stop. Keep
    # this hot path independent of the coordinator, the solver and model roles.
    if len(sys.argv) == 4 and sys.argv[1:3] == ["chat-hook", "--project"]:
        import os
        from pathlib import Path

        from investigator.chat import handle
        from investigator.common import CASE_HOME, dump

        os.umask(0o077)
        print(dump(handle(CASE_HOME.expanduser().resolve(), None, Path(sys.argv[3]))))
        return 0
    from investigator.cli import main

    return main()


raise SystemExit(entry())
