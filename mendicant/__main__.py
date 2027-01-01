"""Mendicant canonical CLI entrypoint.

``mendicant`` (or ``mendicant serve``) starts the single-process FastAPI
server on SQLite (loopback ``127.0.0.1:8787`` by default). ``mendicant
serve --fixture`` uses the fixture SQLite database and never starts legacy
fleet or MCP processes. ``mendicant admin ...`` provides offline status,
migration, config validation, and fixture setup commands.

The legacy Textual TUI, ``--legacy`` flag, and JSON credential/session stores
were removed in 0.2.0a1. Use ``scripts/export_legacy_json.py`` to export
old JSON files read-only into a portable archive.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

logger = logging.getLogger("mendicant")


def _configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=str(level).strip().upper(),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )


def _fixture_db_url() -> str:
    """Deterministic fixture SQLite URL (shared by serve and admin CLI)."""
    from mendicant.api.runner import fixture_database_url

    return fixture_database_url()


def _default_port() -> int:
    raw = os.environ.get("MENDICANT_PORT", "8787").strip()
    try:
        return int(raw)
    except ValueError:
        # Invalid env value is reported cleanly by the port range check (exit 2).
        return 0


def _port_arg(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer port: {value!r}") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"port must be between 1 and 65535: {port}")
    return port


def _build_parser() -> argparse.ArgumentParser:
    from mendicant import __version__

    description = (
        "Mendicant: provider-agnostic red-team assessment API server. "
        "When no subcommand is given, mendicant defaults to 'serve' on "
        "127.0.0.1:8787 (or MENDICANT_HOST / MENDICANT_PORT)."
    )
    epilog = (
        "Examples:\n"
        "  mendicant serve                         # API on http://127.0.0.1:8787\n"
        "  mendicant serve --fixture --db demo.db  # fixture SQLite database\n"
        "  mendicant admin setup-fixture --json    # initialize fixture DB offline\n\n"
        "The legacy Textual TUI and --legacy flag were removed in 0.2.0a1; the "
        "browser GUI arrives in M3. Archive old JSON files with "
        "scripts/export_legacy_json.py."
    )
    parser = argparse.ArgumentParser(
        prog="mendicant",
        description=description,
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite file path or sqlite+aiosqlite URL (overrides MENDICANT_DATABASE_URL / MENDICANT_DB)",
    )
    parser.add_argument(
        "--fixture",
        action="store_true",
        help="use the fixture SQLite database (MENDICANT_FIXTURE_DB or default data dir)",
    )
    parser.set_defaults(
        host=os.environ.get("MENDICANT_HOST", "127.0.0.1"),
        port=_default_port(),
        log_level=os.environ.get("MENDICANT_LOG_LEVEL", "INFO"),
        allow_remote_bind=False,
    )

    subparsers = parser.add_subparsers(dest="command", metavar="{serve,admin}")
    serve = subparsers.add_parser(
        "serve",
        help="run the FastAPI server (default when no subcommand is given)",
        description=(
            "Run the single-process Uvicorn/FastAPI server (workers=1) against "
            "SQLite. Binds loopback by default and refuses non-loopback hosts "
            "without --allow-remote-bind. Browser GUI arrives in M3."
        ),
    )
    serve.add_argument(
        "--host",
        default=os.environ.get("MENDICANT_HOST", "127.0.0.1"),
        help="bind address (default: MENDICANT_HOST or 127.0.0.1; non-loopback requires --allow-remote-bind)",
    )
    serve.add_argument(
        "--port",
        type=_port_arg,
        default=_default_port(),
        help="bind port 1..65535 (default: MENDICANT_PORT or 8787)",
    )
    serve.add_argument(
        "--db",
        default=argparse.SUPPRESS,
        help="SQLite file path or sqlite+aiosqlite URL (overrides MENDICANT_DATABASE_URL / MENDICANT_DB)",
    )
    serve.add_argument(
        "--fixture",
        action="store_true",
        default=argparse.SUPPRESS,
        help="use fixture DB (MENDICANT_FIXTURE_DB or <default_data_dir>/fixture.db) and label fixture mode; never starts legacy fleet/MCP processes",
    )
    serve.add_argument(
        "--dev-local-executor",
        action="store_true",
        help="DEV ONLY: run task tools via host local subprocess executor instead of Docker sandbox (never for production)",
    )
    serve.add_argument(
        "--allow-remote-bind",
        action="store_true",
        help="explicitly allow binding a non-loopback host (prints a security warning)",
    )
    serve.add_argument(
        "--log-level",
        default=os.environ.get("MENDICANT_LOG_LEVEL", "INFO"),
        help="Uvicorn/log level: critical, error, warning, info, debug, trace (default: MENDICANT_LOG_LEVEL or INFO)",
    )
    # Present in top-level --help; actual admin argv is routed via _split_admin_argv
    # so trailing flags like --json and --fixture reach the admin parser intact.
    subparsers.add_parser(
        "admin",
        add_help=False,
        help="administrative operations: status, validate-config, export-diagnostics, check-migrations, upgrade, setup-fixture",
    )
    return parser


def _admin_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mendicant admin",
        description=(
            "Administrative operations (FR-9.05): status, config validation, "
            "diagnostic export, migration checks, and fixture setup. Never "
            "starts the fleet, MCP servers, or any assessment action."
        ),
    )
    parser.add_argument(
        "action",
        choices=[
            "status",
            "validate-config",
            "export-diagnostics",
            "check-migrations",
            "upgrade",
            "setup-fixture",
            "reset-setup-token",
        ],
    )
    parser.add_argument(
        "path",
        nargs="?",
        help="config path (validate-config) or output path (export-diagnostics)",
    )
    parser.add_argument("--db", help="SQLite file path or sqlite+aiosqlite URL (default: $MENDICANT_DB, else fixture DB)")
    parser.add_argument(
        "--fixture",
        action="store_true",
        help="target the fixture SQLite database (default when no --db is given)",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON")
    return parser


def _run_admin_sync(arguments: argparse.Namespace, admin_args: list[str]) -> int:
    import json
    from pathlib import Path

    from mendicant.agents import admin as admin_ops
    from mendicant.db.migrate import upgrade_database

    args = _admin_parser().parse_args(admin_args)

    if args.action == "validate-config":
        if not args.path:
            print("error: validate-config needs a config document path", file=sys.stderr)
            return 2
        report = admin_ops.validate_config_file(Path(args.path))
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            if report["preview"]:
                print(report["preview"])
            for issue in report["issues"]:
                print(f"issue: {issue}")
            print("validation:", "ok" if report["ok"] else "failed")
        return 0 if report["ok"] else 1

    outer_db = getattr(arguments, "db", None)
    outer_fixture = getattr(arguments, "fixture", False)
    database_url = args.db or outer_db or os.environ.get("MENDICANT_DB")
    if args.action != "setup-fixture" and (args.fixture or outer_fixture) and not (args.db or outer_db):
        database_url = None

    if database_url is not None and args.action != "setup-fixture":
        from mendicant.db.base import normalize_database_url

        try:
            database_url = normalize_database_url(database_url)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    if database_url is None or args.action == "setup-fixture":
        try:
            database_url = _fixture_db_url()
        except (RuntimeError, OSError, ValueError) as exc:
            print(f"fixture database setup failed: {exc}", file=sys.stderr)
            return 2

    if args.action == "reset-setup-token":
        from mendicant.db.base import make_engine, session_factory as make_sf
        from mendicant.db.seed import regenerate_setup_token

        async def _reset_token():
            engine = make_engine(database_url)
            try:
                path = await regenerate_setup_token(make_sf(engine))
            finally:
                await engine.dispose()
            return path

        try:
            token_path = asyncio.run(_reset_token())
        except Exception as exc:
            print(f"mendicant admin reset-setup-token failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"ok": True, "token_file": str(token_path)}, indent=2))
        else:
            print(f"setup token regenerated; token file written to {token_path} (mode 0600)")
            print("Restart or call /api/setup with the token from that file.")
        return 0

    if args.action == "setup-fixture":
        upgrade_database(database_url)
        report = asyncio.run(admin_ops.check_migrations(database_url))
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print("fixture database ready (SQLite WAL, migrations at head)")
            print(admin_ops.render_migrations(report))
        return 0 if report["ok"] else 1

    if args.action == "upgrade":
        upgrade_database(database_url)
        report = asyncio.run(admin_ops.check_migrations(database_url))
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print("migrations upgraded to head")
            print(admin_ops.render_migrations(report))
        return 0 if report["ok"] else 1

    if args.action == "status":
        report = asyncio.run(admin_ops.admin_status(database_url))
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(admin_ops.render_status(report))
        return 0 if report["health"]["database"]["status"] == "ok" else 1

    if args.action == "export-diagnostics":
        bundle = asyncio.run(admin_ops.export_diagnostics(database_url))
        payload = json.dumps(bundle, indent=2, sort_keys=True)
        if args.path:
            Path(args.path).write_text(payload + "\n", encoding="utf-8")
            print(f"diagnostic bundle written to {args.path} (redacted)")
        else:
            print(payload)
        return 0

    # check-migrations
    report = asyncio.run(admin_ops.check_migrations(database_url))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(admin_ops.render_migrations(report))
    return 0 if report["ok"] else 1


def _split_admin_argv(argv: list[str]) -> tuple[list[str], list[str] | None]:
    """Split global options from ``admin ...`` args before argparse runs.

    Splits before parsing so ``mendicant admin --help`` shows admin help and
    trailing flags like ``--json`` or ``--fixture`` are never swallowed by
    the global parser. Skips values of global options that take arguments so
    ``--db admin`` never mistakes a path named ``admin`` for the subcommand.
    """
    value_opts = {"--db"}
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in value_opts:
            i += 2
            continue
        if tok == "admin":
            return argv[:i], argv[i + 1 :]
        i += 1
    return argv, None


def _run_serve(arguments: argparse.Namespace) -> int:
    from sqlalchemy.exc import ArgumentError

    from mendicant.api.runner import resolve_serve_database_url, run_server

    try:
        database_url = resolve_serve_database_url(arguments.db, fixture=arguments.fixture)
    except ValueError as exc:
        print(f"mendicant serve: unsupported database URL: {exc}", file=sys.stderr)
        return 2
    except ArgumentError:
        print(
            "mendicant serve: invalid database URL syntax; pass a SQLite file path or sqlite+aiosqlite:// URL",
            file=sys.stderr,
        )
        return 2
    return run_server(
        database_url=database_url,
        host=arguments.host,
        port=arguments.port,
        log_level=arguments.log_level,
        fixture=arguments.fixture,
        allow_remote_bind=arguments.allow_remote_bind,
        dev_local_executor=bool(getattr(arguments, "dev_local_executor", False))
        or os.environ.get("MENDICANT_DEV_LOCAL_EXECUTOR") == "1",
    )


def main(argv: list[str] | None = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    outer_argv, admin_argv = _split_admin_argv(raw_argv)

    parser = _build_parser()
    arguments = parser.parse_args(outer_argv)

    if admin_argv is not None:
        _configure_logging()
        sys.exit(_run_admin_sync(arguments, admin_argv))

    _configure_logging(arguments.log_level)
    try:
        exit_code = _run_serve(arguments)
    except KeyboardInterrupt:
        exit_code = 0
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
