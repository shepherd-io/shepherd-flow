"""Profile CLI — combined profile + curator subcommands.

Phase 1 Batch 2: added curator run --user <id> command.

Design: docs/architecture.md
"""

from .profile import handle_command as _profile_handle, register_subparser as _profile_register
from .curator import register_curator_subparser, handle_curator_command


def register_subparser(subparsers):
    """Register both 'profile' and 'curator' subcommands."""
    _profile_register(subparsers)
    register_curator_subparser(subparsers)


def handle_command(args) -> int:
    """Route to the correct handler."""
    if args.command == "profile":
        return _profile_handle(args)
    elif args.command == "curator":
        return handle_curator_command(args)
    return 1
