"""Command line entry point: python -m app.cli <command>."""
import argparse
import logging
import sys
from pathlib import Path

from sqlalchemy import select

from app.db import get_sessionmaker
from app.fetcher.client import SourceClient
from app.services.ingest import IngestReport, ingest
from app.models import ROLES, User
from app.services.refresh import refresh


def _print(report: IngestReport) -> None:
    print(
        f"{report.status}: version={report.version} rows={report.rows} merged={report.merged_rows} "
        f"active={report.slots_active} deactivated={report.slots_deactivated} needs_review={report.needs_review}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="planr")
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch", help="Update everything from the source website (main plan + electives)")
    fetch.add_argument("--force", action="store_true", help="Update even if the source reports no changes")
    local = sub.add_parser(
        "ingest-file", help="Ingest a local CSV dump (offline development; programme ids are slugs)"
    )
    local.add_argument("paths", type=Path, nargs="+", help="one CSV dump per source site, in configuration order")
    local.add_argument("--force", action="store_true")
    set_role = sub.add_parser(
        "set-role", help="Assign a role to an existing account (e.g. bootstrap the first administrator)"
    )
    set_role.add_argument("email", help="e-mail of an account that has logged in at least once")
    set_role.add_argument("role", choices=ROLES)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    with get_sessionmaker()() as session:
        if args.command == "fetch":
            with SourceClient() as source:
                result = refresh(session, source, force=args.force)
            if result.status == "unchanged":
                print("unchanged: source reports no updates since the last fetch")
            else:
                _print(result.ingest)
                e = result.electives
                print(
                    f"electives: programs={e.programs_linked} links={e.links} "
                    f"unknown_programs={len(e.unknown_programs)} unknown_courses={len(e.unknown_courses)}"
                )
        elif args.command == "set-role":
            users = session.scalars(select(User).where(User.email == args.email.strip().lower())).all()
            if len(users) != 1:
                print(f"error: {len(users)} accounts with e-mail {args.email}", file=sys.stderr)
                return 1
            users[0].role = args.role
            session.commit()
            print(f"{users[0].email}: role={args.role}")
        else:
            _print(ingest(session, [p.read_bytes() for p in args.paths], force=args.force))
    return 0


if __name__ == "__main__":
    sys.exit(main())
