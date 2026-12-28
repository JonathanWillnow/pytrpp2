#!/usr/bin/env python

import argparse
import asyncio
import json
import re
import shutil
import signal
import string
import sys
from datetime import datetime, timedelta
from importlib.metadata import version
from pathlib import Path

import shtab

from pytr.account import login, print_accounts
from pytr.alarms import Alarms
from pytr.check_mappings_pp import print_gap_report
from pytr.conv_pp import Converter
from pytr.details import Details
from pytr.dl import DL
from pytr.event import Event
from pytr.portfolio import PORTFOLIO_COLUMNS, Portfolio
from pytr.rates import RATE_COLUMNS, Rates, parse_isin_input
from pytr.savings_plans import SavingsPlans
from pytr.timeline import Timeline
from pytr.transactions import SUPPORTED_LANGUAGES, TransactionExporter
from pytr.trdl_pp import Downloader as PPDownloader
from pytr.trdl_pp import get_timestamp
from pytr.utils import check_version, get_logger

_TS_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")


# export_pp --incremental re-fetches this much before the last run. TR publishes some events
# after their timestamp, and timeline.py compares UTC timestamps as local time; events that an
# earlier run already exported are removed by id, so the overlap never produces duplicates.
INCREMENTAL_OVERLAP = timedelta(days=7)


def _completed_run_dirs(base_dir: Path) -> list[tuple[datetime, Path]]:
    """Return (run start, folder) for every completed export_pp -D run in base_dir, oldest first.

    A run folder is named YYYY-MM-DD_HH-MM-SS. It counts as completed only if it contains
    events.json and at least one CSV — a run that failed (e.g. at login) leaves an empty
    folder behind, which must not move the incremental start time forward.
    """
    if not base_dir.is_dir():
        return []
    runs = []
    for entry in base_dir.iterdir():
        if not (entry.is_dir() and _TS_PATTERN.match(entry.name)):
            continue
        if not (entry / "events.json").is_file():
            continue
        if not ((entry / "orders.csv").is_file() or (entry / "payments.csv").is_file()):
            continue
        try:
            runs.append((datetime.strptime(entry.name, "%Y-%m-%d_%H-%M-%S"), entry))
        except ValueError:
            pass
    return sorted(runs)


def _find_last_run_timestamp(base_dir: Path) -> datetime | None:
    """Return the start time (naive local) of the most recent completed export run, or None."""
    runs = _completed_run_dirs(base_dir)
    return runs[-1][0] if runs else None


def _exported_event_ids(base_dir: Path) -> set[str]:
    """Return the ids of all events written by completed export runs in base_dir."""
    ids: set[str] = set()
    for _, run_dir in _completed_run_dirs(base_dir):
        try:
            with open(run_dir / "events.json", encoding="utf-8") as fh:
                ids.update(e["id"] for e in json.load(fh) if isinstance(e, dict) and "id" in e)
        except (OSError, ValueError) as e:
            raise RuntimeError(
                f"Cannot read {run_dir / 'events.json'} ({e}). Incremental mode needs it to avoid "
                "duplicate transactions; fix or remove that run folder."
            ) from e
    return ids


def _unconverted_events(base_dir: Path) -> list[dict]:
    """Return the events that no completed run could convert so far, so --incremental can retry them.

    A run lists them in unconverted.json. Their data is taken from its events.json, because they
    may be older than the fetch window.
    """
    pending: dict[str, dict] = {}
    converted: set[str] = set()
    for _, run_dir in _completed_run_dirs(base_dir):
        path = run_dir / "unconverted.json"
        try:
            unconverted = set(json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else set()
            events = json.loads((run_dir / "events.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise RuntimeError(f"Cannot read the run folder {run_dir} ({e}); fix or remove it.") from e
        for event in events:
            if isinstance(event, dict) and "id" in event:
                if event["id"] in unconverted:
                    pending[event["id"]] = event
                else:
                    converted.add(event["id"])
    return [event for event_id, event in pending.items() if event_id not in converted]


def get_main_parser():
    def formatter(prog):
        width = min(shutil.get_terminal_size().columns // 3, 80)
        return argparse.ArgumentDefaultsHelpFormatter(prog, max_help_position=width)

    parser = argparse.ArgumentParser(
        formatter_class=formatter,
        description='Use "%(prog)s command_name --help" to get detailed help to a specific command',
    )
    for grp in parser._action_groups:
        if grp.title == "options":
            grp.title = "Options"
        elif grp.title == "positional arguments":
            grp.title = "Commands"

    parser.add_argument(
        "-V",
        "--version",
        help="Print version information and quit",
        action="store_true",
    )
    parser.add_argument(
        "-v",
        "--verbosity",
        help="Set verbosity level (default: info)",
        choices=["warning", "info", "debug"],
        default="info",
    )
    parser.add_argument(
        "--debug-logfile",
        help="Dump debug logs to a file",
        type=Path,
        default=None,
    )
    parser.add_argument(
        "--debug-log-filter",
        help="Filter debug log types",
        default=None,
    )

    parser_cmd = parser.add_subparsers(help="Desired action to perform", dest="command")

    # help
    parser_help = parser_cmd.add_parser(
        "help",
        help="Print this help message",
        description="Print help message",
        add_help=False,
    )
    parser_help.add_argument("--for-readme", action="store_true", help=argparse.SUPPRESS)

    # parent subparser with common login arguments
    parser_login_args = argparse.ArgumentParser(add_help=False)
    parser_login_args.add_argument("-n", "--phone_no", help="TradeRepublic phone number (international format)")
    parser_login_args.add_argument("-p", "--pin", help="TradeRepublic pin")
    waf_group = parser_login_args.add_mutually_exclusive_group()
    waf_group.add_argument(
        "--waf-token",
        help=(
            "AWS WAF token string or the method to obtain it. Possible values: "
            "\"playwright\" (to use playwright to obtain a token, needs the optional extra: pip install 'pytr[playwright]' && playwright install chromium), "
            '"awswaf" (to use a pure Python implementation to obtain a token, no browser), '
            '"default" (let pytr determine what to do, e.g. by login method used.), '
            "or a token string, e.g. captured from a browser session."
        ),
        default="default",
        dest="waf_token",
    )
    waf_group.add_argument(
        "--no-waf-token",
        help="Skip the AWS WAF token entirely.",
        action="store_const",
        const=None,
        dest="waf_token",
    )
    parser_login_args.add_argument(
        "--account",
        help=(
            "Use another account of this login, e.g. a company account. Give its type "
            '(e.g. "LEGAL_ENTITY"), name or customer id as listed by "pytr accounts". '
            "Defaults to your own account."
        ),
        default=None,
    )
    parser_login_args.add_argument(
        "--store_credentials",
        help="Store credentials (Phone number, pin, cookies) for next usage",
        action="store_true",
        default=False,
    )
    parser_login_args.add_argument(
        "--v2",
        help=(
            "Use the v2 web-login flow: confirm in the Trade Republic mobile app "
            "instead of entering an SMS/notification code. Also supports authenticator-app accounts."
        ),
        action="store_true",
        default=False,
    )

    # parent subparser for lang option
    parser_lang = argparse.ArgumentParser(add_help=False)
    parser_lang.add_argument(
        "-l",
        "--lang",
        help='Two letter language code or "auto" for system language.',
        choices=["auto", *sorted(SUPPORTED_LANGUAGES)],
        default="auto",
    )

    # parent subparser for date-with-time option
    parser_date_with_time = argparse.ArgumentParser(add_help=False)
    parser_date_with_time.add_argument(
        "--date-with-time",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether to include the timestamp in the date column.",
    )

    # parent subparser for decimal-localization option
    parser_decimal_localization = argparse.ArgumentParser(add_help=False)
    parser_decimal_localization.add_argument(
        "--decimal-localization",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Whether to localize decimal numbers.",
    )

    # parent subparser for sorting option
    parser_sort_export = argparse.ArgumentParser(add_help=False)
    parser_sort_export.add_argument(
        "-s",
        "--sort",
        help="Chronologically sort exported csv transactions",
        action="store_true",
    )

    # login
    info = (
        "Check if credentials file exists. If not create it and ask for input. Try to login."
        + " Ask for device reset if needed"
    )
    parser_cmd.add_parser(
        "login",
        formatter_class=formatter,
        parents=[parser_login_args],
        help=info,
        description=info,
    )

    # accounts
    info = "List accounts of this login, e.g. a company accounts or child accounts. Use them with --account"
    parser_cmd.add_parser(
        "accounts",
        formatter_class=formatter,
        parents=[parser_login_args],
        help=info,
        description=info,
    )

    # portfolio
    info = "Show current portfolio"
    parser_portfolio = parser_cmd.add_parser(
        "portfolio",
        formatter_class=formatter,
        parents=[parser_login_args, parser_lang, parser_decimal_localization],
        help=info,
        description=info,
    )
    parser_portfolio.add_argument(
        "--include-watchlist",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Include watchlist.",
    )
    parser_portfolio.add_argument(
        "--ignore",
        default=None,
        metavar="ISINS",
        help="Semicolon or comma separated list of ISINs to exclude from the portfolio, e.g. --ignore US30303M1027;DE0005140008",
    )
    parser_portfolio.add_argument("-o", "--output", help="Output path of CSV file", type=Path)
    parser_portfolio.add_argument(
        "--sort-by-column",
        type=str,
        choices=list(PORTFOLIO_COLUMNS),
        default="netValue",
        help="Sort results by column (default: netValue).",
    )
    parser_portfolio.add_argument(
        "--sort-ascending",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Whether to sort in ascending order.",
    )

    # rates
    info = "Fetch current prices for a list of ISINs given as direct list or CSV input"
    parser_rates = parser_cmd.add_parser(
        "rates",
        formatter_class=formatter,
        parents=[parser_login_args, parser_lang, parser_decimal_localization],
        help=info,
        description=info,
    )
    parser_rates.add_argument(
        "input",
        nargs="*",
        help="ISINs to fetch prices for; comma, semicolon or space separated, e.g. DE0005140008,US0378331005",
        default=[],
    )
    parser_rates.add_argument(
        "-i",
        "--inputfile",
        help="Input file containing ISINs — comma, semicolon, whitespace or newline separated. Used when no ISINs given as positional args. Use '-' for stdin.",
        type=argparse.FileType("r", encoding="utf-8"),
        default=None,
        nargs="?",
    )
    parser_rates.add_argument(
        "-o",
        "--output",
        help="Output path for CSV file (default: stdout).",
        type=Path,
        default=None,
    )
    parser_rates.add_argument(
        "--sort-by-column",
        type=str,
        choices=list(RATE_COLUMNS),
        default="Name",
        help="Sort results by column (default: Name).",
    )
    parser_rates.add_argument(
        "--sort-ascending",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether to sort in ascending order.",
    )

    # details
    info = "Get details for an ISIN"
    parser_details = parser_cmd.add_parser(
        "details",
        formatter_class=formatter,
        parents=[parser_login_args],
        help=info,
        description=info,
    )
    parser_details.add_argument("isin", help="ISIN of intrument")

    # dl_docs
    info = (
        "Download all pdf documents from the timeline and sort them into folders."
        + " Also export account transactions (account_transactions.csv)"
        + " and JSON files with all events (events_with_documents.json and other_events.json)"
    )
    parser_dl_docs = parser_cmd.add_parser(
        "dl_docs",
        formatter_class=formatter,
        parents=[
            parser_login_args,
            parser_lang,
            parser_date_with_time,
            parser_decimal_localization,
            parser_sort_export,
        ],
        help=info,
        description=info,
    )

    parser_dl_docs.add_argument("output", help="Output directory", metavar="PATH", type=Path)
    parser_dl_docs.add_argument(
        "--format",
        help="available variables:\tiso_date, time, title, subtitle, doc_num, id",
        metavar="FORMAT_STRING",
        default="{iso_date} {time} {title}",
    )
    parser_dl_docs.add_argument(
        "--last_days",
        help="Include data from the last N days (0 = include all days, -1 = no update)",
        metavar="DAYS",
        default=0,
        type=int,
    )
    parser_dl_docs.add_argument(
        "--days_until",
        help="Include data up to N days ago (0 = include all days)",
        metavar="DAYS",
        default=0,
        type=int,
    )
    parser_dl_docs.add_argument(
        "--workers",
        help="Number of workers for parallel downloading",
        default=8,
        type=int,
    )
    parser_dl_docs.add_argument("--universal", help="Platform independent file names", action="store_true")
    parser_dl_docs.add_argument(
        "--store-event-database",
        default=True,
        help="Write and maintain an event database file (all_events.json)",
        action=argparse.BooleanOptionalAction,
    )
    parser_dl_docs.add_argument(
        "--scan-for-duplicates",
        default=False,
        help="Scan for duplicate events",
        action=argparse.BooleanOptionalAction,
    )
    parser_dl_docs.add_argument(
        "--dump-raw-data",
        default=False,
        help="Dump more raw data in json format",
        action=argparse.BooleanOptionalAction,
    )
    parser_dl_docs.add_argument(
        "--export-transactions",
        default=True,
        help="Export transactions into a file, e.g. as csv into account_transactions.csv",
        action=argparse.BooleanOptionalAction,
    )
    parser_dl_docs.add_argument(
        "--export-format",
        choices=("json", "csv"),
        default="csv",
        help="The output file format for the transaction export",
    )
    parser_dl_docs.add_argument(
        "--flat",
        default=False,
        help="Do not sort documents into folders and keep their original filenames",
        action="store_true",
    )
    parser_dl_docs.add_argument(
        "--load-event-database",
        help="Debug/analysis option: load events from this all_events.json instead of fetching from TR. Implies --dry-run; document URLs in the database may be expired.",
        metavar="PATH",
        default=None,
        type=Path,
    )
    parser_dl_docs.add_argument(
        "--dry-run",
        default=False,
        help="Create folder structure and empty placeholder files without downloading",
        action="store_true",
    )

    # export_transactions
    info = (
        "Read data from the TR timeline and export transactions into a file, e.g. as csv into account_transactions.csv."
    )
    parser_export_transactions = parser_cmd.add_parser(
        "export_transactions",
        formatter_class=formatter,
        parents=[
            parser_login_args,
            parser_lang,
            parser_date_with_time,
            parser_decimal_localization,
            parser_sort_export,
        ],
        help=info,
        description=info,
    )
    parser_export_transactions.add_argument(
        "--last_days",
        help="Include data from the last N days (0 = include all days, -1 = no update)",
        metavar="DAYS",
        default=0,
        type=int,
    )
    parser_export_transactions.add_argument(
        "--from_timestamp",
        help="Include data from this exact timestamp onwards; overrides --last_days. Local time if no offset given (e.g. 2026-10-01T07:30:00), or with UTC offset (e.g. 2026-10-01T05:30:00+00:00)",
        metavar="TIMESTAMP",
        default=None,
        type=str,
    )
    parser_export_transactions.add_argument(
        "--days_until",
        help="Include data up to N days ago (0 = include all days)",
        metavar="DAYS",
        default=0,
        type=int,
    )
    parser_export_transactions.add_argument(
        "--until_timestamp",
        help="Include data up to this exact timestamp; overrides --days_until. Local time if no offset given (e.g. 2026-10-01T07:30:00), or with UTC offset (e.g. 2026-10-01T05:30:00+00:00)",
        metavar="TIMESTAMP",
        default=None,
        type=str,
    )
    parser_export_transactions.add_argument(
        "--store-event-database",
        default=True,
        help="Write and maintain an event database file (all_events.json)",
        action=argparse.BooleanOptionalAction,
    )
    parser_export_transactions.add_argument(
        "--scan-for-duplicates",
        default=False,
        help="Scan for duplicate events",
        action=argparse.BooleanOptionalAction,
    )
    parser_export_transactions.add_argument(
        "--dump-raw-data",
        default=False,
        help="Dump more raw data in json format",
        action=argparse.BooleanOptionalAction,
    )
    parser_export_transactions.add_argument(
        "--load-event-database",
        help="Load events from this all_events.json file instead of fetching from TR (implies no login)",
        metavar="PATH",
        type=Path,
        default=None,
    )
    parser_export_transactions.add_argument(
        "--export-format",
        "--format",
        choices=("json", "csv"),
        default="csv",
        help="The output file format for the transaction export",
    )
    parser_export_transactions.add_argument(
        "--outputdir",
        help="Output directory",
        metavar="PATH",
        type=Path,
        default=Path("."),
    )
    parser_export_transactions.add_argument(
        "outputfile",
        help="Output file path (optional)",
        type=argparse.FileType("w", encoding="utf-8"),
        nargs="?",
    )

    # get_price_alarms
    info = "Get current price alarms"
    parser_get_price_alarms = parser_cmd.add_parser(
        "get_price_alarms",
        formatter_class=formatter,
        parents=[parser_login_args],
        help=info,
        description=info,
    )
    parser_get_price_alarms.add_argument(
        "input", nargs="*", help="Input data in the form of <ISIN1> <ISIN2> ...", default=[]
    )
    parser_get_price_alarms.add_argument(
        "--outputfile",
        help="Output file path",
        type=argparse.FileType("w", encoding="utf-8"),
        default="-",
        nargs="?",
    )

    # set_price_alarms
    info = "Set new price alarms"
    parser_set_price_alarms = parser_cmd.add_parser(
        "set_price_alarms",
        formatter_class=formatter,
        parents=[parser_login_args],
        help=info,
        description=info,
    )
    parser_set_price_alarms.add_argument(
        "input", nargs="*", help="Input data in the form of <ISIN> <alarm1> <alarm2> ...", default=[]
    )
    parser_set_price_alarms.add_argument(
        "--remove-current-alarms",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether to remove current alarms.",
    )
    parser_set_price_alarms.add_argument(
        "--inputfile",
        help="Input file path",
        type=argparse.FileType("r", encoding="utf-8"),
        default="-",
        nargs="?",
    )

    # export_pp
    info = "Export TR timeline to Portfolio Performance CSV format (payments.csv / orders.csv)"
    parser_export_pp = parser_cmd.add_parser(
        "export_pp",
        formatter_class=formatter,
        parents=[parser_login_args],
        help=info,
        description=info,
    )
    parser_export_pp.add_argument(
        "-D",
        "--dir",
        type=Path,
        default=None,
        help="Main output directory. A timestamped subfolder (YYYY-MM-DD_HH-MM-SS) is created inside it on each run, and events.json, payments.csv, orders.csv are written there (does NOT trigger document download; use -F for that).",
    )
    parser_export_pp.add_argument(
        "-E",
        "--events-file",
        dest="events_file",
        type=Path,
        default=None,
        help="Write raw events to this JSON file.",
    )
    parser_export_pp.add_argument(
        "-P",
        "--payments-file",
        dest="payments_file",
        type=Path,
        default=None,
        help="Write payments to this CSV file.",
    )
    parser_export_pp.add_argument(
        "-O",
        "--orders-file",
        dest="orders_file",
        type=Path,
        default=None,
        help="Write orders to this CSV file.",
    )
    parser_export_pp.add_argument(
        "-F",
        "--docs-dir",
        dest="docs_dir",
        type=Path,
        default=None,
        help="Download PDF documents into this directory (a timestamped subfolder is created automatically).",
    )
    parser_export_pp.add_argument(
        "--workers",
        help="Number of workers for parallel downloading",
        default=8,
        type=int,
    )
    parser_export_pp.add_argument(
        "--last_days",
        help="Include data from the last N days (0 = include all days)",
        metavar="DAYS",
        default=0,
        type=int,
    )
    parser_export_pp.add_argument(
        "--days_until",
        help="Include data up to N days ago (0 = include all days)",
        metavar="DAYS",
        default=0,
        type=int,
    )
    parser_export_pp.add_argument(
        "--incremental",
        action="store_true",
        default=False,
        help=(
            "Only export events not exported by an earlier run. "
            "Scans -D/--dir for completed timestamped run folders, re-fetches from 7 days before the most recent one "
            "and skips events whose id is already in an earlier run's events.json. "
            "Requires -D/--dir. If no completed run is found, all events are fetched."
        ),
    )

    # check_mappings
    info = "Check an events.json for TR event types not covered by the converter (gap detector)"
    parser_check_mappings = parser_cmd.add_parser(
        "check_mappings",
        formatter_class=formatter,
        help=info,
        description=info,
    )
    parser_check_mappings.add_argument(
        "events_file",
        help="Path to the raw events JSON (produced by export_pp -E or -D)",
        type=Path,
    )

    # get_savings_plans
    info = "Get current savings plans"
    parser_get_savings_plans = parser_cmd.add_parser(
        "get_savings_plans",
        formatter_class=formatter,
        parents=[parser_login_args, parser_lang, parser_decimal_localization],
        help=info,
        description=info,
    )
    parser_get_savings_plans.add_argument(
        "--outputfile",
        help="Output file path",
        type=argparse.FileType("w", encoding="utf-8"),
        default="-",
        nargs="?",
    )

    # completion
    info = "Print shell tab completion"
    parser_completion = parser_cmd.add_parser(
        "completion",
        formatter_class=formatter,
        help=info,
        description=info,
    )
    shtab.add_argument_to(parser_completion, "shell", parent=parser)
    return parser


def exit_gracefully(signum, frame):
    # restore the original signal handler as otherwise evil things will happen
    # in input when CTRL+C is pressed, and our signal handler is not re-entrant
    global original_sigint
    signal.signal(signal.SIGINT, original_sigint)

    try:
        if input("\nReally quit? (y/n)> ").lower().startswith("y"):
            sys.exit(1)

    except KeyboardInterrupt:
        print("Ok ok, quitting")
        sys.exit(1)
    # restore the exit gracefully handler here
    signal.signal(signal.SIGINT, exit_gracefully)


def main():
    # store the original SIGINT handler
    global original_sigint
    original_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, exit_gracefully)

    parser = get_main_parser()
    args = parser.parse_args()
    # print(vars(args))

    log = get_logger(__name__, args.verbosity, args.debug_logfile, args.debug_log_filter)
    if args.verbosity.upper() == "DEBUG":
        log.debug("logging is set to debug")

    # Compute the timestamp range to get data for
    not_before = 0
    if hasattr(args, "from_timestamp") and args.from_timestamp is not None:
        not_before = datetime.fromisoformat(args.from_timestamp).astimezone().timestamp()
    elif hasattr(args, "last_days"):
        if args.last_days < 0:
            not_before = float(-1)
        elif args.last_days == 0:
            not_before = float(0)
        else:
            not_before = (datetime.now().astimezone() - timedelta(days=args.last_days)).timestamp()
    not_after = (
        datetime.fromisoformat(args.until_timestamp).astimezone().timestamp()
        if hasattr(args, "until_timestamp") and args.until_timestamp is not None
        else (
            (datetime.now().astimezone() - timedelta(days=args.days_until)).timestamp()
            if hasattr(args, "days_until") and args.days_until > 0
            else float("inf")
        )
    )

    if args.command == "login":
        login(
            phone_no=args.phone_no,
            pin=args.pin,
            store_credentials=args.store_credentials,
            waf_token=args.waf_token,
            v2=args.v2,
            account=args.account,
        )
    elif args.command == "accounts":
        print(
            print_accounts(
                login(
                    phone_no=args.phone_no,
                    pin=args.pin,
                    store_credentials=args.store_credentials,
                    waf_token=args.waf_token,
                    v2=args.v2,
                    account=args.account,
                )
            )
        )
    elif args.command == "portfolio":
        Portfolio(
            login(
                phone_no=args.phone_no,
                pin=args.pin,
                store_credentials=args.store_credentials,
                waf_token=args.waf_token,
                v2=args.v2,
                account=args.account,
            ),
            args.include_watchlist,
            instruments_to_ignore=re.split(r"[,;]", args.ignore) if args.ignore else [],
            lang=args.lang,
            decimal_localization=args.decimal_localization,
            output=args.output,
            sort_by_column=args.sort_by_column,
            sort_descending=not args.sort_ascending,
        ).get()
    elif args.command == "rates":
        isins = parse_isin_input(args.input, args.inputfile)
        if not isins:
            print("No valid ISINs found in input.")
            return -1
        Rates(
            login(
                phone_no=args.phone_no,
                pin=args.pin,
                store_credentials=args.store_credentials,
                waf_token=args.waf_token,
                v2=args.v2,
                account=args.account,
            ),
            isins,
            output=args.output,
            decimal_localization=args.decimal_localization,
            lang=args.lang,
            sort_by_column=args.sort_by_column,
            sort_descending=not args.sort_ascending,
        ).get()
    elif args.command == "details":
        Details(
            login(
                phone_no=args.phone_no,
                pin=args.pin,
                store_credentials=args.store_credentials,
                waf_token=args.waf_token,
                v2=args.v2,
                account=args.account,
            ),
            args.isin,
        ).get()
    elif args.command == "dl_docs":
        DL(
            None
            if args.load_event_database is not None
            else login(
                phone_no=args.phone_no,
                pin=args.pin,
                store_credentials=args.store_credentials,
                waf_token=args.waf_token,
                v2=args.v2,
                account=args.account,
            ),
            args.output,
            args.format,
            not_before,
            not_after,
            args.store_event_database,
            args.scan_for_duplicates,
            args.dump_raw_data,
            args.export_transactions,
            max_workers=args.workers,
            universal_filepath=args.universal,
            lang=args.lang,
            date_with_time=args.date_with_time,
            decimal_localization=args.decimal_localization,
            sort_export=args.sort,
            format_export=args.export_format,
            flat=args.flat,
            load_event_database=args.load_event_database,
            dry_run=args.dry_run,
        ).do_dl()
    elif args.command == "export_transactions":
        if args.outputfile is None and args.outputdir is None:
            print("No output argument given.")
            return -1

        tl = Timeline(
            None
            if not_before == -1 or args.load_event_database is not None
            else login(
                phone_no=args.phone_no,
                pin=args.pin,
                store_credentials=args.store_credentials,
                waf_token=args.waf_token,
                v2=args.v2,
                account=args.account,
            ),
            args.outputdir,
            not_before,
            not_after,
            args.store_event_database,
            args.scan_for_duplicates,
            args.dump_raw_data,
            load_event_database=args.load_event_database,
        )
        asyncio.run(tl.tl_loop())
        events = tl.events

        with (
            (args.outputdir / ("account_transactions." + args.export_format)).open("w", encoding="utf-8")
            if args.outputfile is None
            else args.outputfile as f
        ):
            TransactionExporter(
                lang=args.lang,
                date_with_time=args.date_with_time,
                decimal_localization=args.decimal_localization,
            ).export(
                f,
                [Event.from_dict(item) for item in events],
                sort=args.sort,
                format=args.export_format,
            )
    elif args.command == "get_price_alarms":
        try:
            Alarms(
                login(
                    phone_no=args.phone_no,
                    pin=args.pin,
                    store_credentials=args.store_credentials,
                    waf_token=args.waf_token,
                    v2=args.v2,
                    account=args.account,
                ),
                args.input,
                args.outputfile,
            ).get()
        except ValueError as e:
            print(e)
            return -1
    elif args.command == "set_price_alarms":
        try:
            Alarms(
                login(
                    phone_no=args.phone_no,
                    pin=args.pin,
                    store_credentials=args.store_credentials,
                    waf_token=args.waf_token,
                    v2=args.v2,
                    account=args.account,
                ),
                args.input,
                args.inputfile,
                args.remove_current_alarms,
            ).set()
        except ValueError as e:
            print(e)
            return -1
    elif args.command == "export_pp":
        exported_ids: set[str] = set()
        retry_events: list[dict] = []
        if args.incremental:
            if not args.dir:
                print("--incremental requires -D/--dir to be set.")
                return -1
            last_ts = _find_last_run_timestamp(args.dir)
            if last_ts:
                exported_ids = _exported_event_ids(args.dir)
                retry_events = _unconverted_events(args.dir)
                exported_ids -= {e["id"] for e in retry_events}
                not_before = (last_ts - INCREMENTAL_OVERLAP).astimezone().timestamp()
                log.info(
                    f"Incremental mode: last completed run {last_ts:%Y-%m-%d %H:%M:%S}; fetching events after "
                    f"{last_ts - INCREMENTAL_OVERLAP:%Y-%m-%d %H:%M:%S}, skipping {len(exported_ids)} already exported"
                )
            else:
                log.info(f"Incremental mode: no previous run found in '{args.dir}', fetching all events")

        # Create a timestamped run subfolder and set default output paths inside it
        if args.dir:
            run_dir = args.dir / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            run_dir.mkdir(parents=True, exist_ok=True)
            if not args.events_file:
                args.events_file = run_dir / "events.json"
            if not args.payments_file:
                args.payments_file = run_dir / "payments.csv"
            if not args.orders_file:
                args.orders_file = run_dir / "orders.csv"

        if not any((args.docs_dir, args.events_file, args.payments_file, args.orders_file)):
            print("No output target selected. Use -D <dir> or specify individual output files (-E/-P/-O/-F).")
            return -1

        tr = login(
            phone_no=args.phone_no,
            pin=args.pin,
            store_credentials=args.store_credentials,
            waf_token=args.waf_token,
            v2=args.v2,
        )

        output_path = args.dir if args.dir else Path(".")
        # store_event_database=False: export_pp writes its own per-run events.json and
        # must not merge tl.events with all_events.json. Without this flag,
        # finish_timeline_details() replaces tl.events with the full historical set,
        # causing the doc-download loop to re-queue every historical PDF even in
        # --incremental mode.
        tl = Timeline(tr, output_path, not_before, not_after, store_event_database=False)
        asyncio.run(tl.tl_loop())
        events = [e for e in tl.events if e.get("id") not in exported_ids]
        if len(events) != len(tl.events):
            log.info(f"Incremental mode: dropped {len(tl.events) - len(events)} events exported by earlier runs")

        # Only freshly fetched events have valid document URLs, so retried ones are not downloaded again
        fetched_events = events
        fetched_ids = {e.get("id") for e in events}
        retried = [e for e in retry_events if e["id"] not in fetched_ids]
        if retried:
            log.info(f"Incremental mode: retrying {len(retried)} events that earlier runs could not convert")
            events = events + retried

        # Write raw events first: if anything below fails, the data is still there to inspect
        # (e.g. with check_mappings) without fetching everything from TR again.
        if args.events_file:
            with open(args.events_file, "w", encoding="utf-8") as fh:
                json.dump(events, fh, indent=2)

        if args.docs_dir:
            docs_dir = Path(args.docs_dir) / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            docs_dir.mkdir(parents=True, exist_ok=True)
            log.info(f"Downloading documents into '{docs_dir}'")
            dl = PPDownloader(headers=tr._default_headers_web, max_workers=args.workers)
            files = []
            for event in fetched_events:
                if isinstance(event.get("details"), dict):
                    for section in event["details"].get("sections") or []:
                        if section.get("type") == "documents":
                            for doc in section.get("data") or []:
                                try:
                                    dt = datetime.strptime(doc["detail"], "%d.%m.%Y")
                                except (ValueError, KeyError, TypeError):
                                    dt = get_timestamp(event["timestamp"])
                                doc_url = doc["action"]["payload"]
                                if isinstance(doc_url, dict):
                                    doc_url = f"https://api.traderepublic.com/{doc_url['path']}"
                                try:
                                    ext = doc_url[: doc_url.index("?")]
                                    ext = ext[ext.rindex(".") + 1 :].lower()
                                except ValueError:
                                    ext = "pdf"
                                    # Events without eventType still get a folder instead of aborting the download
                                    event_type = event.get("eventType") or "Unknown"
                                eid = "" if event_type.upper() == "TAX_YEAR_END_REPORT" else f" - {doc['id']}"
                                rel_path = (
                                    Path(string.capwords(event_type, "_"))
                                    / f"{dt:%Y-%m-%d} - {doc['title']}{eid}.{ext}"
                                )
                                files.append((doc_url, rel_path))
            num = len(files)
            skipped = 0
            resolved_docs_dir = docs_dir.resolve()
            for n, (doc_url, rel_path) in enumerate(reversed(files), start=1):
                full_path = docs_dir / rel_path
                try:
                    full_path.resolve().relative_to(resolved_docs_dir)
                except ValueError:
                    log.warning(f"Skipping document with path outside output directory: {rel_path!r}")
                    skipped += 1
                    continue
                if full_path.exists():
                    skipped += 1
                    log.debug(f"Skipping {n}/{num}: '{rel_path}'")
                else:
                    log.info(f"Downloading {n}/{num}: '{rel_path}'")
                    dl.dl(doc_url, full_path)
            dl.wait()
            if num - skipped:
                log.info(f"Downloaded {num - skipped} files.")
            if skipped:
                log.info(f"Skipped {skipped} files (already present).")

        if args.payments_file or args.orders_file:
            report = Converter().convert(events, args.payments_file, args.orders_file)
            if args.dir and report.gaps:
                with open(run_dir / "unconverted.json", "w", encoding="utf-8") as fh:
                    json.dump([issue.event_id for issue in report.gaps], fh)
            print_gap_report(events, report)

    elif args.command == "check_mappings":
        with open(args.events_file, encoding="utf-8") as fh:
            events = json.load(fh)
        print(f"check_mappings: {len(events)} events in {args.events_file.name}")
        print_gap_report(events)
    elif args.command == "get_savings_plans":
        SavingsPlans(
            login(
                phone_no=args.phone_no,
                pin=args.pin,
                store_credentials=args.store_credentials,
                waf_token=args.waf_token,
                v2=args.v2,
                account=args.account,
            ),
            args.outputfile,
            decimal_localization=args.decimal_localization,
            lang=args.lang,
        ).get()
    elif args.version:
        installed_version = version("pytr")
        print(installed_version)
        check_version(installed_version)
    else:
        if hasattr(args, "for_readme") and args.for_readme:
            parser.formatter_class = lambda prog: argparse.ArgumentDefaultsHelpFormatter(
                "pytr", max_help_position=40, width=120
            )
        parser.print_help()


if __name__ == "__main__":
    main()
