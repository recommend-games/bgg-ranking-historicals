#!/usr/bin/env -S uv run --script

# /// script
# requires-python = ">=3.14"
# dependencies = [
#     "gitpython",
#     "tzdata",
# ]
# ///

"""Add rankings from BGG's official data dumps to the archive.

Reads dumps as downloaded by board-game-scraper (zip files holding a single
boardgames_ranks.csv) or as plain CSV files, and copies each CSV unchanged to
the output directory, named after the time of the export in UTC
(YYYY-MM-DDTHH-MM-SS.csv), like the scraped snapshots.

The modification time of a zip entry is BGG's local time (US Central, Dallas),
so it is converted from America/Chicago to UTC. It is checked against the date
in the zip's file name (e.g. boardgames_ranks_2026-12-04.zip).

Plain CSV files carry no export time. Their date is taken from the file name
and the time is set to midnight BGG time; files without a date in their name
are skipped.

Dumps with the same content as a file already in the output directory are
skipped, whatever their name, so copies like "… (2).zip" are added only once.

With --delete-sources, source files are deleted once all their CSVs are
committed: their Git blob IDs must be in HEAD under the output directory.
"""

import argparse
import hashlib
import logging
import re
import sys
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from git import Repo

LOGGER = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = "dumps"
DATE_FORMAT = "%Y-%m-%dT%H-%M-%S"
BGG_TIMEZONE = ZoneInfo("America/Chicago")
SOURCE_GLOBS = ("*.zip", "*.csv")
FILE_NAME_DATE_REGEX = re.compile(r"(\d{4}-\d{2}-\d{2})")
# Errors raised when reading corrupt or truncated files
READ_ERRORS = (OSError, EOFError, zipfile.BadZipFile, zlib.error)

EXPECTED_HEADER = (
    "id",
    "name",
    "yearpublished",
    "rank",
    "bayesaverage",
    "average",
    "usersrated",
    "is_expansion",
    "abstracts_rank",
    "cgs_rank",
    "childrensgames_rank",
    "familygames_rank",
    "partygames_rank",
    "strategygames_rank",
    "thematic_rank",
    "wargames_rank",
)
REQUIRED_COLUMNS = frozenset(EXPECTED_HEADER[:7])


class FileNameDateError(ValueError):
    """The date in a file name is missing or doesn't match the export date."""


@dataclass(frozen=True)
class Dump:
    """A single ranking CSV from a BGG data dump, read lazily."""

    path: Path
    member: str | None  # Entry in a zip archive, None for a plain CSV
    timestamp: datetime

    @property
    def source(self) -> str:
        """Human readable name of the source."""
        return f"{self.path.name}:{self.member}" if self.member else self.path.name

    @property
    def file_name(self) -> str:
        """File name in the archive, based on the export time in UTC."""
        return f"{self.timestamp.astimezone(UTC).strftime(DATE_FORMAT)}.csv"

    def read(self) -> bytes:
        """Read the content of the CSV."""
        if self.member is None:
            return self.path.read_bytes()
        with zipfile.ZipFile(self.path) as archive:
            return archive.read(self.member)


def default_source() -> Path:
    """The dump directory of board-game-scraper, next to this repo's main checkout.

    Uses the main checkout rather than this file's directory, so the default
    also works when running from a linked worktree.
    """

    try:
        main_checkout = Path(Repo(BASE_DIR).common_dir).resolve().parent
    except Exception:  # Not a Git repo, fall back to this file's directory
        main_checkout = BASE_DIR
    return main_checkout.parent / "board-game-scraper" / "feeds" / "bgg_dump"


def file_name_date(path: Path) -> date | None:
    """Parse the first date (YYYY-MM-DD) in a file name, if any."""

    match = FILE_NAME_DATE_REGEX.search(path.name)
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def date_problem(path: Path, member: str, export_date: date) -> str | None:
    """Describe a mismatch between the file name and the export date, if any."""

    name_date = file_name_date(path)
    if name_date is None:
        return f"<{path.name}> has no date in its file name"
    if name_date != export_date:
        return (
            f"date in file name <{path.name}> ({name_date}) doesn't match "
            f"the export date of <{member}> ({export_date})"
        )
    return None


def report_date_problem(problem: str, *, strict: bool) -> None:
    """Raise in strict mode, log a warning otherwise."""
    if strict:
        raise FileNameDateError(problem)
    LOGGER.warning("%s", problem)


def parse_header(content: bytes) -> tuple[str, ...]:
    """Parse the column names from the first line of a CSV."""
    first_line = content.split(b"\n", 1)[0].decode("utf-8-sig").strip()
    return tuple(column.strip().strip('"') for column in first_line.split(","))


def is_valid(source: str, content: bytes) -> bool:
    """Check that the content looks like a BGG ranking CSV."""

    header = parse_header(content)

    if header == EXPECTED_HEADER:
        return True

    missing = REQUIRED_COLUMNS - set(header)
    if missing:
        LOGGER.error(
            "<%s> is missing the columns %s, skipping",
            source,
            sorted(missing),
        )
        return False

    LOGGER.warning(
        "<%s> has an unexpected header, adding it anyway: %s",
        source,
        ",".join(header),
    )
    return True


def csv_entries(archive: zipfile.ZipFile) -> Iterator[zipfile.ZipInfo]:
    """The CSV entries in a zip archive."""
    for info in archive.infolist():
        if info.is_dir() or not info.filename.lower().endswith(".csv"):
            LOGGER.debug("Skipping entry <%s> in <%s>", info.filename, archive.filename)
            continue
        yield info


def scan_zip(path: Path, *, strict: bool = False) -> Iterator[Dump]:
    """Find all CSV files in a zip archive."""

    with zipfile.ZipFile(path) as archive:
        for info in csv_entries(archive):
            # The entry's time is BGG's local time
            timestamp = datetime(*info.date_time, tzinfo=BGG_TIMEZONE)
            problem = date_problem(path, info.filename, timestamp.date())
            if problem:
                report_date_problem(problem, strict=strict)
            yield Dump(path=path, member=info.filename, timestamp=timestamp)


def scan_csv(path: Path, *, strict: bool = False) -> Iterator[Dump]:
    """Use a plain CSV file, dated by its file name at midnight BGG time."""

    name_date = file_name_date(path)

    if name_date is None:
        problem = f"<{path.name}> is a plain CSV without a date in its file name"
        if strict:
            raise FileNameDateError(problem)
        LOGGER.error("%s, skipping", problem)
        return

    LOGGER.warning(
        "<%s> is a plain CSV without an export time, using midnight BGG time on %s",
        path,
        name_date,
    )
    yield Dump(
        path=path,
        member=None,
        timestamp=datetime.combine(name_date, time(), tzinfo=BGG_TIMEZONE),
    )


def find_files(sources: Iterable[str | Path]) -> Iterator[Path]:
    """Find dump files in the given files and directories."""

    for source in sources:
        source = Path(source).resolve()
        if source.is_dir():
            for glob in SOURCE_GLOBS:
                yield from source.glob(glob)
        elif source.is_file():
            yield source
        else:
            LOGGER.error("Source <%s> does not exist, skipping", source)


def scan_dumps(
    sources: Iterable[str | Path],
    *,
    strict: bool = False,
) -> Iterator[Dump]:
    """Find all dumps in the given files and directories, without reading them."""

    for path in sorted(set(find_files(sources))):
        suffix = path.suffix.lower()
        try:
            if suffix == ".zip":
                dumps = list(scan_zip(path, strict=strict))
            elif suffix == ".csv":
                dumps = list(scan_csv(path, strict=strict))
            else:
                LOGGER.warning("Unknown file type <%s>, skipping", path)
                continue
        except READ_ERRORS as exc:
            LOGGER.error("Unable to read <%s>, skipping: %r", path, exc)
            continue

        if not dumps and suffix == ".zip":
            LOGGER.warning("No CSV found in <%s>", path)

        yield from dumps


def sha256_file(path: Path) -> str:
    """SHA-256 digest of a file."""
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def git_blob_id(content: bytes) -> str:
    """The ID Git gives a file with this content (without any filters)."""
    header = f"blob {len(content)}\0".encode()
    return hashlib.sha1(header + content).hexdigest()


def committed_blob_ids(repo: Repo, out_dir: Path) -> set[str]:
    """IDs of all files under out_dir in the repo's HEAD commit."""

    work_tree = Path(repo.working_tree_dir).resolve()
    try:
        rel_dir = out_dir.relative_to(work_tree)
    except ValueError as exc:
        raise ValueError(f"<{out_dir}> is not inside the repo <{work_tree}>") from exc

    if not repo.head.is_valid():
        return set()

    # Lines look like "<mode> blob <id>\t<path>"
    output = repo.git.ls_tree("-r", "HEAD", "--", rel_dir.as_posix())
    return {line.split()[2] for line in output.splitlines() if line}


def delete_persisted_sources(
    *,
    sources: Iterable[str | Path],
    persisted: set[str],
    dry_run: bool = False,
) -> int:
    """Delete source files whose CSVs are all committed to the repo.

    Files that can't be read, zips with anything but CSVs in them, and files
    with any CSV that isn't committed are kept.
    """

    deleted = 0
    kept = 0

    for path in sorted(set(find_files(sources))):
        suffix = path.suffix.lower()
        try:
            if suffix == ".zip":
                with zipfile.ZipFile(path) as archive:
                    entries = [i for i in archive.infolist() if not i.is_dir()]
                    others = [
                        i.filename
                        for i in entries
                        if not i.filename.lower().endswith(".csv")
                    ]
                    if others:
                        LOGGER.info(
                            "<%s> contains other files than CSVs (%s), keeping it",
                            path,
                            ", ".join(others),
                        )
                        kept += 1
                        continue
                    blob_ids = [git_blob_id(archive.read(info)) for info in entries]
            elif suffix == ".csv":
                blob_ids = [git_blob_id(path.read_bytes())]
            else:
                continue
        except READ_ERRORS as exc:
            LOGGER.warning("Unable to read <%s>, keeping it: %r", path, exc)
            kept += 1
            continue

        if not blob_ids:
            LOGGER.info("<%s> contains no CSV, keeping it", path)
            kept += 1
            continue

        missing = sum(blob_id not in persisted for blob_id in blob_ids)
        if missing:
            LOGGER.info(
                "<%s> has %d CSV(s) that aren't committed, keeping it",
                path,
                missing,
            )
            kept += 1
            continue

        LOGGER.info(
            "%s <%s>, all its content is committed",
            "Would delete" if dry_run else "Deleting",
            path,
        )
        deleted += 1
        if not dry_run:
            path.unlink()

    LOGGER.info(
        "%s %d source file(s), kept %d",
        "Would delete" if dry_run else "Deleted",
        deleted,
        kept,
    )

    return deleted


def add_dumps(
    *,
    sources: Iterable[str | Path],
    out_dir: str | Path,
    repo_dir: str | Path,
    commit: bool = True,
    delete_sources: bool = False,
    strict: bool = False,
    dry_run: bool = False,
) -> int:
    """Copy dumps missing from out_dir, committing each file unless commit is False.

    In strict mode, a missing or mismatched date in a file name raises a
    FileNameDateError before anything is written.

    With delete_sources, source files are deleted afterwards if all their CSVs
    are committed to the repo (in a dry run: committed or about to be).
    """

    out_dir = Path(out_dir).resolve()
    repo = Repo(repo_dir)

    if delete_sources:
        # Fail early if out_dir isn't inside the repo
        committed_blob_ids(repo, out_dir)

    if commit and not dry_run and repo.index.diff("HEAD"):
        raise RuntimeError(
            "There are staged changes in the repo, commit or unstage them first"
        )

    LOGGER.info(
        "Adding dumps to <%s>%s",
        out_dir,
        " (dry run)" if dry_run else "",
    )

    # Scan all sources first, so strict mode fails before anything is written
    dumps = sorted(
        scan_dumps(sources, strict=strict),
        key=lambda d: (d.timestamp, d.source),
    )
    LOGGER.info("Found %d dump(s)", len(dumps))

    # Content digest -> file name, for files in out_dir and those added in this run
    digests: dict[str, str] = {}
    if out_dir.is_dir():
        existing_files = sorted(out_dir.glob("*.csv"))
        LOGGER.info("Indexing %d existing file(s) in <%s>", len(existing_files), out_dir)
        for path in existing_files:
            digests.setdefault(sha256_file(path), path.name)
    added_names: set[str] = set()
    # Git blob IDs of the files that would be committed, for dry runs
    added_blob_ids: set[str] = set()

    added = 0
    broken: list[str] = []

    for dump in dumps:
        out_path = out_dir / dump.file_name

        try:
            content = dump.read()
        except READ_ERRORS as exc:
            LOGGER.error("Unable to read <%s>, skipping: %r", dump.source, exc)
            broken.append(dump.source)
            continue

        if not is_valid(dump.source, content):
            continue

        digest = hashlib.sha256(content).hexdigest()

        same_content = digests.get(digest)
        if same_content is not None:
            LOGGER.debug(
                "<%s> has the same content as <%s>, skipping",
                dump.source,
                same_content,
            )
            continue

        if dump.file_name in added_names or out_path.exists():
            LOGGER.warning(
                "<%s> already exists with different content than <%s>, skipping",
                out_path.name,
                dump.source,
            )
            continue

        LOGGER.info("Adding <%s> as <%s>", dump.source, out_path)
        digests[digest] = dump.file_name
        added_names.add(dump.file_name)
        added += 1

        if dry_run:
            print(out_path)
            if commit:
                added_blob_ids.add(git_blob_id(content))
            continue

        out_dir.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(content)

        if commit:
            repo.index.add([out_path])
            rel_path = out_path.relative_to(Path(repo.working_tree_dir).resolve())
            repo.index.commit(f"{dump.source} -> {rel_path}")

    LOGGER.info("Added %d dump(s)%s", added, " (dry run)" if dry_run else "")

    if broken:
        LOGGER.error(
            "Skipped %d unreadable dump(s): %s",
            len(broken),
            ", ".join(broken),
        )

    if delete_sources:
        # Only what's in HEAD now counts as persisted
        persisted = committed_blob_ids(repo, out_dir) | added_blob_ids
        delete_persisted_sources(
            sources=sources,
            persisted=persisted,
            dry_run=dry_run,
        )

    return added


def check_dumps(sources: Iterable[str | Path], *, strict: bool = False) -> list[Path]:
    """Test all source files, return the broken ones.

    Corrupt files and invalid CSVs are always broken. A missing or mismatched
    date in the file name is a warning, or makes the file broken in strict mode.
    """

    broken: list[Path] = []
    paths = sorted(set(find_files(sources)))
    LOGGER.info("Checking %d file(s)", len(paths))

    for path in paths:
        errors: list[str] = []
        date_problems: list[str] = []

        try:
            if path.suffix.lower() == ".zip":
                with zipfile.ZipFile(path) as archive:
                    for info in csv_entries(archive):
                        problem = date_problem(
                            path, info.filename, date(*info.date_time[:3])
                        )
                        if problem:
                            date_problems.append(problem)
                    bad_member = archive.testzip()
                if bad_member is not None:
                    errors.append(f"bad CRC in <{bad_member}>")
            else:
                if file_name_date(path) is None:
                    date_problems.append(
                        f"<{path.name}> is a plain CSV without a date in its file name"
                    )
                if not is_valid(path.name, path.read_bytes()):
                    errors.append("invalid header")
        except READ_ERRORS as exc:
            errors.append(repr(exc))

        for problem in date_problems:
            if strict:
                errors.append(problem)
            else:
                LOGGER.warning("%s", problem)

        if not errors:
            LOGGER.debug("<%s> is OK", path.name)
            continue

        LOGGER.error("<%s> is broken: %s", path, "; ".join(errors))
        broken.append(path)

    LOGGER.info("Found %d broken file(s) out of %d", len(broken), len(paths))

    return broken


def _parse_args():
    source = default_source()

    parser = argparse.ArgumentParser(
        description="Add rankings from BGG's official data dumps to the archive.",
    )
    parser.add_argument(
        "sources",
        nargs="*",
        default=[source],
        help=f"Dump files (.zip or .csv) or directories (default: {source})",
    )
    parser.add_argument(
        "--out-dir",
        "-o",
        default=BASE_DIR / DEFAULT_OUT_DIR,
        help=f"Output directory (default: {DEFAULT_OUT_DIR}/ in this repo)",
    )
    parser.add_argument(
        "--repo",
        "-r",
        default=BASE_DIR,
        help="The repo to commit to (default: this repo)",
    )
    parser.add_argument(
        "--no-commit",
        "-C",
        action="store_true",
        help="Only write the files, don't commit them",
    )
    parser.add_argument(
        "--delete-sources",
        "-D",
        action="store_true",
        help="Delete source files whose CSVs are all committed to the repo",
    )
    parser.add_argument(
        "--strict",
        "-s",
        action="store_true",
        help="Fail if a file name has no date or one that doesn't match the export date",
    )
    parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Dry run, only print the files that would be added",
    )
    parser.add_argument(
        "--check",
        "-c",
        action="store_true",
        help="Only test the source files and print the broken ones (implies --dry-run)",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="count",
        default=0,
        help="Log level (repeat for more verbosity)",
    )
    return parser.parse_args()


def main():
    """CLI entry point."""

    args = _parse_args()

    logging.basicConfig(
        stream=sys.stderr,
        level=logging.DEBUG if args.verbose > 0 else logging.INFO,
        format="%(asctime)s %(levelname)-8.8s [%(name)s:%(lineno)s] %(message)s",
    )

    LOGGER.info(args)

    if args.check:
        broken = check_dumps(args.sources, strict=args.strict)
        for path in broken:
            print(path)
        sys.exit(1 if broken else 0)

    try:
        add_dumps(
            sources=args.sources,
            out_dir=args.out_dir,
            repo_dir=args.repo,
            commit=not args.no_commit,
            delete_sources=args.delete_sources,
            strict=args.strict,
            dry_run=args.dry_run,
        )
    except FileNameDateError as exc:
        LOGGER.critical("Strict mode, nothing was added: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
