"""Command-line interface. The only module that prints for users."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
from pydantic import ValidationError

from haveyoursay_builder import __version__
from haveyoursay_builder.api import PortalClient, run_in_sessions
from haveyoursay_builder.catalogue import (
    Catalogue,
    DetailsResult,
    list_is_fresh,
    Plan,
    Selection,
    load_catalogue,
    now_iso,
    plan,
    refresh_details,
    refresh_list,
    search,
    select,
    write_tables,
)
from haveyoursay_builder.config import Config, DataConfig, PrivacyConfig, example_config, load_config
from haveyoursay_builder.fetch import FetchResult, changed_groups, fetch_selection, groups_for
from haveyoursay_builder.files import (
    FilesResult,
    attachment_list,
    copy_existing,
    download_files,
    file_columns,
    missing,
    remove_leftovers,
)
from haveyoursay_builder.store import (
    LAYOUT_VERSION,
    PRIVACY_OPTIONS,
    merge_into_dataset,
    read_manifest,
    record_files,
    subset_dataset,
    write_manifest,
)
from haveyoursay_builder.translate import (
    MIN_CONTEXT,
    Server,
    ServerError,
    texts_to_translate,
    translate_texts,
    write_translations_table,
)
from haveyoursay_builder.texts import (
    OCR_TOOLS,
    extract_texts,
    files_to_read,
    package_version,
    record_crashes,
    write_texts_table,
)

# The commands, with the one-line help shown to users.
COMMANDS = {
    "init": "write a template config file",
    "index": "refresh the catalogue of all initiatives and publications on the portal",
    "search": "find initiatives in the catalogue by words in their titles",
    "build": "collect what a config file selects and write the tables",
    "update": "top up an existing dataset with what is new on the portal",
    "subset": "select from a dataset you hold (e.g. the ready-made one) without asking the portal",
    "download": "fetch the published ready-made dataset",
    "status": "show what a dataset holds and what is missing",
    "files": "download attached files for the fetched feedback",
    "texts": "extract text from downloaded files",
    "translate": "translate attachment texts into English with a local model server",
    "export": "write a flat table as CSV for spreadsheets",
}
SEARCH_LIMIT = 20
# A build needing more requests than this asks before it starts (unless --yes).
CONFIRM_ABOVE = 2000
# Details checked more recently than this are not fetched again by `build`.
FRESH_DETAILS = timedelta(hours=6)


# Build the argument parser with one subcommand per command.
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="haveyoursay",
        description="Build research-ready datasets from the Commission's Have Your Say portal.",
    )
    parser.add_argument("--version", action="version", version=f"haveyoursay-builder {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
        help="folder for the catalogue and the provided dataset (default: ./data)",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="command")
    commands = {name: subparsers.add_parser(name, help=text, parents=[common]) for name, text in COMMANDS.items()}

    commands["init"].add_argument("path", nargs="?", type=Path, default=Path("config.yaml"))
    commands["index"].add_argument(
        "--full", action="store_true", help="fetch the details of every initiative again"
    )
    commands["index"].add_argument("--requests-per-session", type=int, default=500)
    commands["search"].add_argument("words", nargs="+", help="words that must all occur")
    commands["search"].add_argument("--limit", type=int, default=SEARCH_LIMIT)
    commands["build"].add_argument("config", type=Path)
    commands["build"].add_argument(
        "--dry-run", action="store_true", help="show what would be collected and stop"
    )
    commands["build"].add_argument("--yes", action="store_true", help="do not ask before a large build")
    commands["status"].add_argument("dataset", type=Path, help="the dataset folder")
    commands["subset"].add_argument("config", type=Path, help="a config file: what to select, and where to write it")
    commands["subset"].add_argument("--from", dest="source", type=Path, required=True,
                                    help="the dataset to select from, e.g. the ready-made one")
    commands["update"].add_argument("dataset", type=Path, help="the dataset folder")
    commands["update"].add_argument(
        "--recheck", action="store_true",
        help="read every publication again (finds feedback removed or rejected later; takes as long as a build)")
    commands["update"].add_argument("--requests-per-session", type=int, default=500)
    commands["files"].add_argument("dataset", type=Path, help="the dataset folder")
    commands["files"].add_argument(
        "--copy-from", type=Path, help="a folder of files named <attachment_id>.<extension> to copy first"
    )
    commands["files"].add_argument("--requests-per-session", type=int, default=2000)
    commands["files"].add_argument("--limit", type=int, help="download at most this many files")
    commands["texts"].add_argument("dataset", type=Path, help="the dataset folder")
    commands["texts"].add_argument(
        "--ocr", choices=OCR_TOOLS, default="rapidocr",
        help="text recognition for pages without text: rapidocr (default, through docling), "
             "ocria-nano (needs the extra 'ocria'; see its licence) or none",
    )
    commands["texts"].add_argument("--limit", type=int, help="read at most this many files")
    commands["texts"].add_argument("--redo", action="store_true", help="read every file again")
    commands["texts"].add_argument("--retry-failed", action="store_true", help="read failed files again")
    commands["translate"].add_argument("dataset", type=Path, help="the dataset folder")
    commands["translate"].add_argument(
        "--server", default="http://localhost:8089", help="an OpenAI-style server, e.g. llama-server (see README)")
    commands["translate"].add_argument("--workers", type=int, default=8, help="chunks sent at a time (server slots)")
    commands["translate"].add_argument("--limit", type=int, help="translate at most this many texts")
    commands["translate"].add_argument("--max-chars", type=int, help="leave longer texts for later")
    commands["translate"].add_argument(
        "--min-chars", type=int, help="only texts longer than this (to split work between two machines)")
    commands["translate"].add_argument(
        "--retry-flagged", action="store_true",
        help="check flagged texts again and translate again only the chunks still flagged")
    return parser


# --- init ---------------------------------------------------------------------------------


# Write the template config, refusing to overwrite an existing file.
def command_init(args: argparse.Namespace) -> int:
    if args.path.exists():
        print(f"{args.path} exists already; not overwritten.", file=sys.stderr)
        return 1
    args.path.parent.mkdir(parents=True, exist_ok=True)
    args.path.write_text(example_config(), encoding="utf-8")
    print(f"Wrote {args.path}. Edit it, then run: haveyoursay build {args.path} --dry-run")
    return 0


# --- index --------------------------------------------------------------------------------


# Refresh the catalogue: the list of initiatives, then the details that are due.
def command_index(args: argparse.Namespace) -> int:
    folder = args.data_dir / "catalogue"
    started = now_iso()
    state: dict = {"list": None, "details": DetailsResult()}

    # A complete read of the list from the last hours is not repeated (e.g. after a crash).
    if not args.full and list_is_fresh(folder, FRESH_DETAILS):
        state["list"] = "fresh"

    # One session's work; called again after each pause, it continues where it stopped.
    def work(client: PortalClient) -> None:
        if state["list"] is None:
            state["list"] = refresh_list(folder, client, progress=True)
        refresh_details(folder, client, full=args.full, since=started, progress=True, result=state["details"])

    outcome = run_in_sessions(
        work, folder / "sessions.csv", "index", requests_per_session=args.requests_per_session
    )
    counts = write_tables(folder)
    listed, details = state["list"], state["details"]
    if listed == "fresh":
        print("List: read completely less than six hours ago; not read again.")
    elif listed is not None:
        print(f"List: {listed.listed:,} initiatives ({listed.new:,} new), read {listed.sweeps} time(s).")
        if not listed.complete:
            print(
                f"The portal reports {listed.total:,} initiatives but {listed.listed:,} were seen; "
                "no initiative is marked as gone this time. Run `haveyoursay index` again to fill the gap."
            )
    print(f"Details fetched: {len(details.fetched):,}.")
    if details.failed:
        print(f"Not available from the portal: {', '.join(str(i) for i in sorted(details.failed))}.")
    print(
        f"Catalogue in {folder}: {counts['initiatives']:,} initiatives, "
        f"{counts['publications']:,} publications, {counts['publication_documents']:,} documents."
    )
    if outcome == "refused":
        print("The portal refused requests. Run `haveyoursay index` again later to continue.")
        return 1
    return 0


# --- search -------------------------------------------------------------------------------


# Print the initiatives whose titles (and, with details, publications and summary) match.
def command_search(args: argparse.Namespace) -> int:
    catalogue = load_catalogue(args.data_dir / "catalogue")
    if catalogue is None:
        print("No catalogue yet. Run `haveyoursay index` first.", file=sys.stderr)
        return 1
    found = search(catalogue, " ".join(args.words))
    if found.empty:
        print("No initiative matches all of these words.")
        return 0
    for row in found.head(args.limit).itertuples():
        year = "    " if pd.isna(row.published_date) else row.published_date.year
        act_type = "" if pd.isna(row.act_type) else row.act_type
        print(f"{row.initiative_id:>6}  {year}  {act_type:<14} {row.title}")
        print(f"{'':>8}{row.url}")
        if pd.isna(row.details_checked_at):
            print(f"{'':>8}(no details yet)")
            continue
        own = catalogue.publications_of([row.initiative_id])
        for publication in own[own["feedback_kind"] != "none"].itertuples():
            print(f"{'':>8}{publication_line(catalogue, publication, row.initiative_id)}")
    if len(found) > args.limit:
        print(f"... and {len(found) - args.limit:,} more. Add words, or use --limit.")
    missing = catalogue.missing_details()
    if missing:
        print(f"Note: {len(missing):,} initiatives have no details yet; only their titles were searched.")
    return 0


# One line describing a publication with feedback, as seen from one initiative.
def publication_line(catalogue: Catalogue, publication, initiative_id: int) -> str:
    line = (
        f"{publication.publication_id:>6}  {publication.feedback_kind:<16} {publication.type:<20} "
        f"{publication.feedback_reported:>7,} feedback"
    )
    if publication.answers_published == True:  # noqa: E712 (nullable column)
        line += "  answers published"
    others = [i for i in catalogue.initiatives_of(publication.publication_id) if i != initiative_id]
    if others:
        line += f"  shared with {', '.join(str(i) for i in others)}"
    return line


# --- build --------------------------------------------------------------------------------


# Load a config, printing readable messages instead of a traceback when it is wrong.
def read_config(path: Path) -> Config | None:
    try:
        return load_config(path)
    except FileNotFoundError:
        print(f"No such config file: {path}", file=sys.stderr)
    except ValidationError as error:
        print(f"{path} has problems:", file=sys.stderr)
        for problem in error.errors():
            where = ".".join(str(part) for part in problem["loc"]) or "(top level)"
            print(f"  {where}: {problem['msg']}", file=sys.stderr)
    return None


# Fetch the details of chosen initiatives that are missing or due. Details checked within
# the last hours (for instance by `index` just before) count as fresh.
def refresh_selected(folder: Path, ids: list[int], config: Config) -> str:
    since = (datetime.now() - FRESH_DETAILS).isoformat(timespec="seconds")
    details = DetailsResult()
    outcome = run_in_sessions(
        lambda client: refresh_details(folder, client, ids=ids, since=since, result=details),
        folder / "sessions.csv",
        "build: details",
        requests_per_session=config.processing.requests_per_session,
        delay=config.processing.request_delay,
    )
    if details.fetched:
        print(f"Checked the details of {len(details.fetched):,} initiatives on the portal.")
        write_tables(folder)
    return outcome


# Show what a config selects and what collecting it costs, then collect it.
def command_build(args: argparse.Namespace) -> int:
    config = read_config(args.config)
    if config is None:
        return 2
    folder = args.data_dir / "catalogue"
    # Make sure the selected initiatives' details are there and fresh before planning.
    if config.data.mode == "fixed":
        ids = config.data.initiatives
    else:
        catalogue = load_catalogue(folder)
        if catalogue is None:
            print("No catalogue yet. Run `haveyoursay index` first.", file=sys.stderr)
            return 2
        ids = select(catalogue, config.data).initiative_ids
    if refresh_selected(folder, ids, config) == "refused":
        print("The portal refused requests. Try again later.", file=sys.stderr)
        return 1
    catalogue = load_catalogue(folder)
    if catalogue is None:
        print("No catalogue yet. Run `haveyoursay index` first.", file=sys.stderr)
        return 2
    selection = select(catalogue, config.data)
    if selection.unknown_ids:
        ids = ", ".join(str(i) for i in selection.unknown_ids)
        print(f"Not found on the portal: {ids}.", file=sys.stderr)
        return 2
    if selection.problems:
        for problem in selection.problems:
            print(problem, file=sys.stderr)
        return 2
    estimate = plan(selection, config.processing)
    print_plan(catalogue, selection, estimate)
    if args.dry_run:
        print("Dry run: no feedback was fetched.")
        return 0
    if estimate.requests > CONFIRM_ABOVE and not args.yes and sys.stdin.isatty():
        if input(f"This takes {estimate.requests:,} requests. Continue? [y/N] ").strip().lower() != "y":
            print("Cancelled.")
            return 0
    return collect(config, catalogue, selection)


# Fetch a selection into its dataset folder and merge it; prints a summary.
def collect(config: Config, catalogue: Catalogue, selection: Selection) -> int:
    dataset = config.output.output_directory / config.output.dataset_name
    manifest = read_manifest(dataset) or {}
    held_options = manifest.get("privacy", {})
    narrower = [option for option in PRIVACY_OPTIONS if held_options.get(option) and not getattr(config.privacy, option)]
    if narrower:
        print(
            f"{dataset} was built with {', '.join(narrower)} switched on. A dataset only grows, so it "
            "cannot be continued with narrower settings; choose another dataset_name.",
            file=sys.stderr,
        )
        return 2
    groups = groups_for(list(selection.publications["publication_id"]), catalogue.publications)
    started = build_started(dataset, config)
    result = FetchResult()
    written = catalogue.publications[catalogue.publications["feedback_kind"] == "written_feedback"]
    written_reported = dict(zip(written["publication_id"].astype(int), written["feedback_reported"].astype(int)))
    outcome = run_in_sessions(
        lambda client: fetch_selection(
            dataset, client, groups, config.privacy, started, progress=True, result=result,
            written_reported=written_reported,
        ),
        dataset / "log" / "sessions.csv",
        "build",
        requests_per_session=config.processing.requests_per_session,
        delay=config.processing.request_delay,
    )
    privacy = {option: bool(held_options.get(option)) or getattr(config.privacy, option) for option in PRIVACY_OPTIONS}
    selections = manifest.get("selections", []) + [{"at": started, "data": config.data.model_dump(mode="json")}]
    publication_ids = [member for group in groups for member in group.members]
    tables = merge_into_dataset(
        dataset, catalogue, publication_ids, set(selection.initiative_ids),
        {"metadata": config.metadata.model_dump(), "privacy": privacy, "selections": selections},
    )
    if outcome == "finished":
        (dataset / "cache" / "build.json").unlink(missing_ok=True)
    print_summary(dataset, tables, publication_ids, result)
    if outcome == "refused":
        print("The portal refused requests. Run the same build again later to continue.")
        return 1
    return 0


# When the current build of a dataset began. A build that was interrupted is continued by
# running the same config again: publications finished since then are not read twice.
def build_started(dataset: Path, config: Config) -> str:
    path = dataset / "cache" / "build.json"
    settings = json.dumps({"data": config.data.model_dump(mode="json"), "privacy": config.privacy.model_dump()}, sort_keys=True)
    if path.exists():
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("settings") == settings:
            return state["started"]
    started = now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"started": started, "settings": settings}), encoding="utf-8")
    return started


# Print what a build collected, and what is incomplete.
def print_summary(dataset: Path, tables: dict, publication_ids: list[int], result: FetchResult) -> None:
    feedback, coverage = tables["feedback"], tables["coverage"]
    now = coverage[coverage["publication_id"].isin(publication_ids)]
    print(f"Dataset: {dataset}")
    print(f"Feedback held: {len(feedback):,}; attachments listed: {len(tables['attachments']):,}.")
    if not now.empty:
        print(
            f"This build: {int(now['returned'].sum()):,} feedback returned, {int(now['kept'].sum()):,} kept, "
            f"{int(now['left_out_without_organisation'].sum()):,} left out without organisation, "
            f"{int(now['left_out_rejected'].sum()):,} left out as rejected."
        )
        incomplete = now[~now["complete"].astype(bool)]
        if not incomplete.empty:
            ids = ", ".join(str(i) for i in incomplete["publication_id"])
            print(f"Not complete (see coverage.parquet): {ids}.")
    if result.without_feedback:
        ids = ", ".join(str(i) for i in result.without_feedback)
        print(f"Reported feedback, but the portal returns none for: {ids}.")
    if result.failed:
        ids = ", ".join(str(i) for i in result.failed)
        print(f"Failed (portal errors; the next build tries again): {ids}.")


# Print a selection and its estimate.
def print_plan(catalogue: Catalogue, selection: Selection, estimate: Plan) -> None:
    titles = catalogue.initiatives.set_index("initiative_id")["title"]
    print(f"Selected {estimate.initiatives:,} initiatives.")
    publications = selection.publications
    for initiative_id in selection.initiative_ids[:SEARCH_LIMIT]:
        print(f"{initiative_id:>6}  {titles.get(initiative_id, '')}")
        own = set(catalogue.publications_of([initiative_id])["publication_id"])
        for publication in publications[publications["publication_id"].isin(own)].itertuples():
            print(f"{'':>8}{publication_line(catalogue, publication, initiative_id)}")
    if len(selection.initiative_ids) > SEARCH_LIMIT:
        print(f"... and {len(selection.initiative_ids) - SEARCH_LIMIT:,} more.")
    if not selection.too_large.empty:
        ids = ", ".join(str(i) for i in selection.too_large["publication_id"])
        print(f"Set aside as too large (max_feedback_per_publication): {ids}.")
    if selection.missing_details:
        print(f"{len(selection.missing_details):,} selected initiatives have no details (the portal did not return them).")
    minutes = max(1, round(estimate.hours * 60))
    duration = f"{estimate.hours:.1f} hours" if estimate.hours >= 1 else f"{minutes} minute{'s' * (minutes > 1)}"
    print(
        f"To collect: {estimate.publications:,} publications with {estimate.feedback_reported:,} feedback "
        f"reported, {estimate.answer_tables:,} answer tables. Shared publications count once."
    )
    print(f"Estimate: {estimate.requests:,} requests in {estimate.sessions:,} session(s), about {duration}.")
    print("Attachments are counted once the feedback is fetched.")


# --- status -------------------------------------------------------------------------------


# Show what a dataset holds, what is incomplete, and the last sessions.
def command_status(args: argparse.Namespace) -> int:
    dataset = args.dataset
    manifest = read_manifest(dataset)
    if manifest is None:
        print(f"{dataset} is not a dataset folder (no dataset.json).", file=sys.stderr)
        return 2
    print(f"Dataset: {dataset}")
    print(f"Built with haveyoursay-builder {manifest.get('package_version')}; created {manifest.get('created_at')}, "
          f"updated {manifest.get('updated_at')}; {len(manifest.get('selections', []))} selection(s).")
    options = [name for name, on in manifest.get("privacy", {}).items() if on]
    print(f"Privacy options switched on: {', '.join(options) if options else 'none (organisations only, no names)'}.")
    initiatives = pd.read_parquet(dataset / "initiatives.parquet", columns=["initiative_id", "selected"])
    coverage = pd.read_parquet(dataset / "coverage.parquet")
    feedback = pd.read_parquet(dataset / "feedback.parquet", columns=["feedback_kind", "submitted_at"])
    print(f"Initiatives: {len(initiatives):,} ({int(initiatives['selected'].sum()):,} selected).")
    incomplete = coverage[~coverage["complete"].astype(bool)]
    print(f"Publications checked: {len(coverage):,}; complete {len(coverage) - len(incomplete):,}; "
          f"refused by the portal {int(coverage['refused'].notna().sum()):,}.")
    if not incomplete.empty:
        print(f"  Not complete: {', '.join(str(i) for i in incomplete['publication_id'].head(20))}"
              f"{' …' if len(incomplete) > 20 else ''}")
    kinds = feedback["feedback_kind"].value_counts().to_dict()
    print(f"Feedback: {len(feedback):,} ({', '.join(f'{k} {v:,}' for k, v in kinds.items())}), "
          f"{feedback['submitted_at'].min():%Y-%m-%d} to {feedback['submitted_at'].max():%Y-%m-%d}.")
    attachments = pd.read_parquet(dataset / "attachments.parquet")
    if "file_status" in attachments:
        files = attachments["file_status"].value_counts().to_dict()
        print(f"Attachments: {len(attachments):,}; files: {', '.join(f'{k} {v:,}' for k, v in files.items())}.")
    else:
        print(f"Attachments: {len(attachments):,}; no files yet (run `haveyoursay files`).")
    log = dataset / "log" / "sessions.csv"
    if log.exists():
        print("Last sessions:")
        for line in log.read_text(encoding="utf-8").splitlines()[1:][-3:]:
            print(f"  {line}")
    return 0


# --- files --------------------------------------------------------------------------------


# Copy files from an earlier collection, download the missing ones, record what happened.
def command_files(args: argparse.Namespace) -> int:
    dataset = args.dataset
    if not (dataset / "attachments.parquet").exists():
        print(f"{dataset} has no attachments table. Run `haveyoursay build` first.", file=sys.stderr)
        return 2
    remove_leftovers(dataset)
    previous = pd.read_parquet(dataset / "attachments.parquet")
    listed = attachment_list(dataset)
    result = FilesResult()
    if args.copy_from:
        copy_existing(dataset, args.copy_from, listed, result)
        print(f"Copied {result.copied:,} files from {args.copy_from}.")
    todo = missing(dataset, listed)
    if args.limit is not None:
        todo = todo.head(args.limit)
    stated = todo["size"].sum() / 1e9
    print(f"{len(listed):,} attachments; {len(todo):,} files to download (about {stated:.1f} GB).")
    outcome = run_in_sessions(
        lambda client: download_files(dataset, client, todo, result, progress=True),
        dataset / "log" / "sessions.csv",
        "files",
        requests_per_session=args.requests_per_session,
    )
    attachments = record_files(dataset, file_columns(dataset, listed, result, previous))
    counts = attachments["file_status"].value_counts().to_dict()
    print(f"Downloaded {result.downloaded:,}. Files by status: {counts}.")
    if outcome == "refused":
        print("The portal refused requests. Run `haveyoursay files` again later to continue.")
        return 1
    return 0


# --- update -------------------------------------------------------------------------------


# The initiatives and publications a dataset's stored selections pick from today's catalogue.
def stored_selection(manifest: dict, catalogue: Catalogue) -> tuple[set[int], list[int]]:
    initiative_ids: set[int] = set()
    publication_ids: set[int] = set()
    for entry in manifest.get("selections", []):
        selection = select(catalogue, DataConfig.model_validate(entry["data"]))
        initiative_ids |= {int(i) for i in selection.initiative_ids}
        publication_ids |= {int(i) for i in selection.publications["publication_id"]}
    return initiative_ids, sorted(publication_ids)


# Top up a dataset: refresh the catalogue, check each selected publication with one request, read
# again those that are new or changed (every one with --recheck), and merge. The selections and
# privacy settings are the dataset's own, from its manifest.
def command_update(args: argparse.Namespace) -> int:
    dataset = args.dataset
    manifest = read_manifest(dataset)
    if not manifest or not manifest.get("selections"):
        print(f"{dataset} is not a dataset made by `haveyoursay build`.", file=sys.stderr)
        return 2
    if (dataset / "cache" / "build.json").exists():
        print(f"A build of {dataset} is unfinished. Run the same build again first.", file=sys.stderr)
        return 2
    folder = args.data_dir / "catalogue"
    held = manifest.get("privacy", {})
    privacy = PrivacyConfig(**{option: bool(held.get(option)) for option in PRIVACY_OPTIONS})
    # An interrupted update continues: its start and the answers so far are kept in cache/update.json.
    progress_file = dataset / "cache" / "update.json"
    saved = json.loads(progress_file.read_text(encoding="utf-8")) if progress_file.exists() else {}
    if saved.get("recheck") != bool(args.recheck):
        saved = {}
    # To the microsecond: a record written in the same second, before this update, still counts as older.
    started = saved.get("started") or datetime.now().isoformat(timespec="microseconds")
    checked: dict[int, bool] = {int(k): v for k, v in saved.get("checked", {}).items()}
    state: dict = {"list": None, "details": DetailsResult(), "catalogue": None, "changed": []}
    result = FetchResult()

    # Keep the answers so far, so that a stopped update does not ask again.
    def save_progress() -> None:
        progress_file.parent.mkdir(parents=True, exist_ok=True)
        progress_file.write_text(json.dumps({"started": started, "recheck": bool(args.recheck), "checked": checked}),
                                 encoding="utf-8")

    # One session's work; called again after each pause, it continues where it stopped.
    def work(client: PortalClient) -> None:
        if state["list"] is None:
            state["list"] = "fresh" if list_is_fresh(folder, FRESH_DETAILS) else refresh_list(folder, client, progress=True)
        if state["catalogue"] is None:
            refresh_details(folder, client, since=started, progress=True, result=state["details"])
            write_tables(folder)
            state["catalogue"] = load_catalogue(folder)
            state["selected"], publication_ids = stored_selection(manifest, state["catalogue"])
            held_ids = pd.read_parquet(dataset / "coverage.parquet", columns=["publication_id"])["publication_id"]
            publication_ids = sorted(set(publication_ids) | {int(i) for i in held_ids})  # held ones are checked too
            state["groups"] = groups_for(publication_ids, state["catalogue"].publications)
        try:
            state["changed"] = changed_groups(dataset, client, state["groups"], checked, recheck=args.recheck,
                                              progress=True)
        finally:
            save_progress()
        publications = state["catalogue"].publications
        written = publications[publications["feedback_kind"] == "written_feedback"]
        fetch_selection(dataset, client, state["changed"], privacy, started, progress=True, result=result,
                        written_reported=dict(zip(written["publication_id"].astype(int),
                                                  written["feedback_reported"].astype(int))))

    outcome = run_in_sessions(
        work, dataset / "log" / "sessions.csv", "update", requests_per_session=args.requests_per_session
    )
    if state["catalogue"] is None:
        print("The portal refused requests before anything was checked. Try again later.", file=sys.stderr)
        return 1
    publication_ids = [member for group in state["changed"] for member in group.members]
    updates = manifest.get("updates", []) + [{"at": started, "checked": len(checked), "read_again": len(state["changed"]),
                                              "recheck": bool(args.recheck), "finished": outcome == "finished"}]
    tables = merge_into_dataset(dataset, state["catalogue"], publication_ids, state["selected"], {"updates": updates})
    if outcome == "finished":
        progress_file.unlink(missing_ok=True)
    print(f"Checked {len(checked):,} publications (or groups of shared questionnaires); "
          f"read again {len(state['changed']):,} that were new or had changed.")
    print_summary(dataset, tables, publication_ids, result)
    if outcome == "refused":
        print("The portal refused requests. Run `haveyoursay update` again later to continue.")
        return 1
    return 0


# --- subset -------------------------------------------------------------------------------


# Select what a config describes from a dataset held already and write it as a dataset of its own.
def command_subset(args: argparse.Namespace) -> int:
    config = read_config(args.config)
    if config is None:
        return 2
    source = args.source
    held = read_manifest(source)
    catalogue = load_catalogue(source)
    if held is None or catalogue is None:
        print(f"{source} is not a dataset folder (no dataset.json or catalogue tables).", file=sys.stderr)
        return 2
    selection = select(catalogue, config.data)
    for problem in selection.problems:
        print(problem, file=sys.stderr)
    if selection.problems:
        return 2
    if selection.unknown_ids:
        print(f"Not in {source}: {', '.join(str(i) for i in selection.unknown_ids)}.", file=sys.stderr)
    target = config.output.output_directory / config.output.dataset_name
    if target.resolve() == source.resolve() or (target / "dataset.json").exists():
        print(f"{target} holds a dataset already; choose another dataset_name.", file=sys.stderr)
        return 2
    privacy = held.get("privacy", {})
    wider = [o for o in PRIVACY_OPTIONS if getattr(config.privacy, o) and not privacy.get(o)]
    if wider:
        print(f"Note: {source} was collected without {', '.join(wider)}; a subset cannot add them "
              "(use `build` for that).")
    now = now_iso()
    manifest = {
        "metadata": config.metadata.model_dump(), "privacy": privacy,
        "selections": [{"at": now, "data": config.data.model_dump(mode="json")}],
        "subset_of": {"dataset": source.name, "updated_at": held.get("updated_at"), "release": held.get("release")},
        "texts": held.get("texts"), "translations": held.get("translations"),
        "layout_version": LAYOUT_VERSION, "package_version": __version__, "created_at": now, "updated_at": now,
        "selected_initiatives": sorted(selection.initiative_ids),
    }
    rows = subset_dataset(source, target, set(selection.initiative_ids),
                          {int(i) for i in selection.publications["publication_id"]}, manifest)
    print(f"Wrote {target}: {rows['initiatives']:,} initiatives, {rows['publications']:,} publications, "
          f"{rows['feedback']:,} feedback, {rows.get('attachments', 0):,} attachments, "
          f"{rows.get('attachment_texts', 0):,} texts, {rows.get('attachment_translations', 0):,} translations.")
    print("`haveyoursay update` tops it up from the portal; `haveyoursay files` fetches its attached files.")
    return 0


# --- texts --------------------------------------------------------------------------------

OCRIA_LICENCE = (
    "Note: OCRia-nano-1's licence binds its output too. Organisations above USD 2 million revenue or "
    "funding may use it only for personal use or research (see the README)."
)


TEXTS_BATCH = 2_000  # files read between writes of the table


# Extract the text of downloaded files, merge it into attachment_texts, record the settings.
def command_texts(args: argparse.Namespace) -> int:
    dataset = args.dataset
    if not (dataset / "attachments.parquet").exists():
        print(f"{dataset} has no attachments table. Run `haveyoursay build` first.", file=sys.stderr)
        return 2
    try:
        import docling  # noqa: F401
    except ImportError:
        print('Text extraction needs docling: pip install "haveyoursay-builder[pdf]"', file=sys.stderr)
        return 2
    if args.ocr == "ocria-nano":
        print(OCRIA_LICENCE)
    crashed = record_crashes(dataset)
    if crashed:
        print(f"{crashed} file(s) stopped the last run; recorded as failed (try again with --retry-failed).")
    files = files_to_read(dataset, redo=args.redo, retry_failed=args.retry_failed)
    if args.limit is not None:
        files = files.head(args.limit)
    print(f"{len(files):,} files to read (about {int(files['pages'].fillna(0).sum()):,} pages).")
    interrupted, extracted, failed = False, 0, 0
    try:  # in batches, writing the table after each, so finished texts can be used during a long run
        for start in range(0, len(files), TEXTS_BATCH):
            batch = files.iloc[start:start + TEXTS_BATCH]
            if len(files) > TEXTS_BATCH:
                print(f"Batch {start // TEXTS_BATCH + 1} of {-(-len(files) // TEXTS_BATCH)}")
            result = extract_texts(dataset, batch, args.ocr, progress=True)
            extracted, failed = extracted + result.extracted, failed + len(result.failed)
            write_texts_table(dataset, only=set(batch["file_sha256"]))
        print(f"Read {extracted:,} files; {failed:,} failed.")
    except KeyboardInterrupt:
        interrupted = True
        print("Stopped. Writing what was read so far; run the command again to continue.")
    table = write_texts_table(dataset)
    manifest = read_manifest(dataset) or {}
    manifest["texts"] = {"ocr": args.ocr, "docling": package_version("docling"), "updated_at": now_iso()}
    write_manifest(dataset, manifest)
    print(f"attachment_texts: {len(table):,} rows; by status {table['status'].value_counts().to_dict()}; "
          f"by method {table['method'].value_counts().to_dict()}.")
    return 130 if interrupted else 0


# --- translate ----------------------------------------------------------------------------

CHARS_PER_HOUR = 1_300_000  # HY-MT3 Q8 with llama-server, 8 slots, on an M4 Max (25 November)


# Translate attachment texts not in English, merge into attachment_translations, record the model.
def command_translate(args: argparse.Namespace) -> int:
    dataset = args.dataset
    if not (dataset / "attachment_texts.parquet").exists():
        print(f"{dataset} has no attachment texts yet. Run `haveyoursay texts` first.", file=sys.stderr)
        return 2
    server = Server(args.server)
    try:
        model = server.connect()
    except ServerError as error:
        print(f"{error}. Start the server first (see the README).", file=sys.stderr)
        return 2
    if server.context is not None and server.context < MIN_CONTEXT:
        print(f"Warning: the server gives each slot {server.context:,} tokens of context; start it with a larger "
              f"-c (slots x 8192) so long chunks are not cut off.", file=sys.stderr)
    todo = texts_to_translate(dataset, max_chars=args.max_chars, retry_flagged=args.retry_flagged,
                              min_chars=args.min_chars)
    if args.limit is not None:
        todo = todo.head(args.limit)
    chars = int(todo["chars"].sum()) if len(todo) else 0
    print(f"{len(todo):,} texts to translate with {model} ({chars / 1e6:.1f} million characters; "
          f"about {chars / CHARS_PER_HOUR:.1f} hours at the speed measured on an M4 Max).")
    interrupted = False
    try:
        result = translate_texts(dataset, todo, server, workers=args.workers, progress=True)
        print(f"Translated {result.texts:,} texts ({result.chunks:,} chunks, {result.flagged:,} flagged).")
        if result.stopped:
            print(f"Stopped: {result.stopped}. Run the command again to continue.", file=sys.stderr)
    except KeyboardInterrupt:
        interrupted = True
        print("Stopped. Finished chunks are kept; run the command again to continue.")
    table = write_translations_table(dataset)
    manifest = read_manifest(dataset) or {}
    manifest["translations"] = {"model": model, "updated_at": now_iso()}
    write_manifest(dataset, manifest)
    print(f"attachment_translations: {len(table):,} rows; by status {table['status'].value_counts().to_dict()}.")
    if interrupted:
        return 130
    return 1 if result.stopped else 0


# --- main ---------------------------------------------------------------------------------

HANDLERS = {
    "init": command_init,
    "index": command_index,
    "search": command_search,
    "build": command_build,
    "files": command_files,
    "status": command_status,
    "texts": command_texts,
    "translate": command_translate,
    "update": command_update,
    "subset": command_subset,
}


# Entry point of the console script.
def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    handler = HANDLERS.get(args.command)
    if handler is None:
        print(f"'{args.command}' is not implemented yet.", file=sys.stderr)
        return 2
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
