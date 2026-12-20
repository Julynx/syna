"""Application entrypoint for Syna AI agent."""

import argparse
import sys


def main() -> None:
    """Start the interactive agent loop."""
    from .runtime import configure_runtime

    parser = argparse.ArgumentParser(prog="syna-cli")
    parser.add_argument(
        "--unleashed",
        action="store_true",
        help="run tools directly on the host without container isolation",
    )
    arguments = parser.parse_args()
    configure_runtime(arguments.unleashed)

    import selfupdate

    from .config import load_auto_update_enabled
    from .conversation.ask import ask_loop
    from .state import close_docker_client
    from .windows_console import clear_inherited_ctrl_c_ignore

    clear_inherited_ctrl_c_ignore()
    if selfupdate.check("syna-agent", enabled=load_auto_update_enabled()):
        return
    try:
        ask_loop()
    except ValueError as exc:
        print(f"\n  ! Configuration error: {exc}")
        print("\n    Please run 'syna' or 'syna-setup' to complete first-time setup.\n")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n  + (Received CTRL+C)")
        sys.exit(0)
    finally:
        try:
            from .runtime import is_unleashed

            if not is_unleashed():
                print("  + (Cleaning up container and shutting down, please wait...)")
                close_docker_client()
                print("  + (Cleanup finished. Goodbye!)\n")
            else:
                print("  + (Goodbye!)\n")
        except KeyboardInterrupt:
            pass
