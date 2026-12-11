"""CLI entry point for the ShellServices bug-fix factory."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import load_settings
from .db import BugfixStore
from .orchestrator import Orchestrator

_DEFAULT_DB_PATH = str(Path(__file__).resolve().parents[2] / "data" / "bugfix_factory.db")


def _cmd_poll(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = BugfixStore(args.db or _DEFAULT_DB_PATH)
    orchestrator = Orchestrator(settings, store)
    new_ids = orchestrator.poll_and_pickup()
    print(f"Pickup query matched; {len(new_ids)} NEW bug(s) picked up this run:")
    for bug_id in new_ids:
        bug = store.get_bug(bug_id)
        print(f"  AB#{bug['ado_id']}: {bug['title']}")
    total = len(store.list_bugs())
    print(f"Total bugs known: {total}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = BugfixStore(args.db or _DEFAULT_DB_PATH)
    orchestrator = Orchestrator(settings, store)
    bug = store.get_bug_by_ado_id(args.ado_id)
    if bug is None:
        print(f"Bug AB#{args.ado_id} is not known locally yet. Run `bff poll` first.")
        return 1
    print(f"Running pipeline for AB#{args.ado_id}: {bug['title']} (authorize={args.authorize})")
    orchestrator.run_pipeline_for_bug(bug["id"], authorize=args.authorize)
    final = store.get_bug(bug["id"])
    print(f"Final status: {final['status']}")
    for sr in store.list_stage_runs(bug["id"]):
        print(f"  [{sr['stage']} r{sr['round']}] {sr['status']} {sr['verdict']} - {sr['summary'][:100]}")
    return 0 if final["status"] == "done" else 1


def _cmd_ui(args: argparse.Namespace) -> int:
    settings = load_settings()
    db_path = args.db or _DEFAULT_DB_PATH
    if not settings.coding.shellservices_checkout_path:
        print(
            "Cannot start the UI: coding.shellservices_checkout_path is empty. "
            "Set it to your local ShellServices checkout in config/config.yaml."
        )
        return 1
    if not Path(settings.coding.shellservices_checkout_path).exists():
        print(
            "Cannot start the UI: coding.shellservices_checkout_path does not exist: "
            f"{settings.coding.shellservices_checkout_path}"
        )
        return 1
    try:
        import uvicorn

        from .web import create_app
    except RuntimeError as exc:
        print(f"Cannot start the UI: {exc}")
        return 1
    except ImportError as exc:
        print(f"Cannot start the UI: {exc}. Run: pip install -e .[web]")
        return 1

    app = create_app(settings, db_path=db_path)
    print(f"ShellServices Bug-fix Factory UI starting on http://{args.host}:{args.port}")
    print(f"  db: {db_path}")
    print("  Automation is OFF until you click 'Start automation' in the UI.")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bff", description="ShellServices bug-fix factory")
    subparsers = parser.add_subparsers(dest="command", required=True)

    poll_parser = subparsers.add_parser("poll", help="Query Azure DevOps once and pick up any new matching bugs.")
    poll_parser.add_argument("--db", default=None)
    poll_parser.set_defaults(func=_cmd_poll)

    run_parser = subparsers.add_parser("run", help="Run the full 5-stage pipeline for one bug by its Azure DevOps ID.")
    run_parser.add_argument("--ado-id", type=int, required=True)
    run_parser.add_argument("--authorize", action="store_true",
                            help="Allow the Draft PR stage to actually commit/push/create a PR.")
    run_parser.add_argument("--db", default=None)
    run_parser.set_defaults(func=_cmd_run)

    ui_parser = subparsers.add_parser("ui", help="Start the local web UI/API.")
    ui_parser.add_argument("--db", default=None)
    ui_parser.add_argument("--host", default="127.0.0.1")
    ui_parser.add_argument("--port", type=int, default=8899)
    ui_parser.set_defaults(func=_cmd_ui)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
