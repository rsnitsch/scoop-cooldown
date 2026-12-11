#!/usr/bin/env python3
import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import typing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path

from rich import box
from rich.console import Console
from rich.highlighter import ReprHighlighter
from rich.logging import RichHandler
from rich.table import Table

logger = logging.getLogger(__name__)
console = Console()

DURATION_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)([hdw])$", re.IGNORECASE)


def get_version() -> str:
    """Return the installed package version."""
    try:
        return package_version("scoop-cooldown")
    except PackageNotFoundError:
        return "unknown"


@dataclass(slots=True)
class PackageAction:
    """Represents the evaluated state and planned action for a Scoop package."""

    name: str
    installed_version: str
    target_version: str
    action: str  # "upgrade", "cooldown", "too-new"
    age: str
    note: str = ""


@dataclass(slots=True)
class ExecutionResult:
    """Represents the actual outcome after attempting an upgrade."""

    name: str
    previous_version: str
    target_version: str
    actual_version: str
    status: str  # "success", "unchanged", "failed"
    detail: str = ""


@dataclass(slots=True)
class AppCandidate:
    """Pre-parsed metadata for an installed Scoop application."""

    name: str
    app_dir: Path
    bucket_name: str
    bucket_dir: Path
    manifest_rel: Path
    installed_version: str
    latest_version: str
    is_held: bool


@dataclass(slots=True)
class PlannedUpgrade:
    """Represents a concrete upgrade to execute (latest bucket HEAD or an intermediate commit)."""

    app: AppCandidate
    target_version: str
    target_commit: str | None = None


class CooldownHighlighter(ReprHighlighter):
    """Extend Rich's ReprHighlighter to match duration tokens like '3d', '3.5d', or '12h'."""

    highlights: typing.ClassVar = [
        *ReprHighlighter.highlights,
        r"(?P<number>(?<!\w)\d+(?:\.\d+)?[hdws]\b)",
    ]


def setup_logging(verbose: bool) -> None:
    """Configure root logging with RichHandler."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[
            RichHandler(
                console=console,
                rich_tracebacks=True,
                markup=True,
                show_path=verbose,
                highlighter=CooldownHighlighter(),
            )
        ],
    )


def parse_duration(value: str) -> timedelta:
    """Parse a duration string like '12h', '3d', or '1.5w' into a timedelta."""
    match = DURATION_PATTERN.match(value.strip())
    if not match:
        raise argparse.ArgumentTypeError(
            f"Invalid duration '{value}'. Expected format: <number>[h|d|w] (e.g., 12h, 3d, 1w)."
        )

    amount = float(match.group(1))
    unit = match.group(2).lower()

    if unit == "h":
        return timedelta(hours=amount)
    if unit == "d":
        return timedelta(days=amount)
    return timedelta(weeks=amount)


def format_number(value: float) -> str:
    """Format a number without '.0' when it represents an integer value."""
    rounded = round(value, 1)
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:.1f}"


def format_age(delta: timedelta) -> str:
    """Format a timedelta into a compact human-readable string."""
    total_hours = delta.total_seconds() / 3600
    if round(total_hours, 1) < 24:
        return f"{format_number(total_hours)}h"
    return f"{format_number(total_hours / 24)}d"


def get_scoop_root() -> Path:
    """Resolve the Scoop installation root directory."""
    env_scoop = os.environ.get("SCOOP")
    if env_scoop:
        return Path(env_scoop)
    return Path.home() / "scoop"


def get_shallow_oldest_commit_date(git_bin: str, bucket_dir: Path) -> datetime | None:
    """Return the oldest commit timestamp if the repository is a shallow clone, else None."""
    if not (bucket_dir / ".git" / "shallow").is_file():
        return None

    result = run_command(
        [git_bin, "log", "--max-parents=0", "--format=%cI"],
        cwd=bucket_dir,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None

    # A shallow repo can theoretically have multiple boundary commits; pick the oldest
    dates = [
        datetime.fromisoformat(line.strip()).astimezone(UTC) for line in result.stdout.splitlines() if line.strip()
    ]
    return min(dates) if dates else None


def run_command(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run an external command and return the completed process."""
    logger.debug("Running command: %s (cwd=%s)", " ".join(cmd), cwd)
    time_start = time.time()
    result = subprocess.run(  # noqa: S603
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )
    duration = time.time() - time_start
    logger.debug("Command finished after %.1fs: %s (cwd=%s)", duration, " ".join(cmd), cwd)
    return result


def should_refresh_buckets(buckets_dir: Path, refresh_interval: timedelta, now: datetime) -> bool:
    """Check if the main bucket was fetched recently enough to skip 'scoop update'."""
    if refresh_interval <= timedelta(0):
        return True

    fetch_head = buckets_dir / "main" / ".git" / "FETCH_HEAD"
    if not fetch_head.is_file():
        return True

    last_fetch = datetime.fromtimestamp(fetch_head.stat().st_mtime, tz=UTC)
    age = now - last_fetch
    if age < refresh_interval:
        logger.info(
            "[dim]Skipping 'scoop update' (last refresh %s ago, interval: %s).[/dim]",
            format_age(age),
            format_age(refresh_interval),
        )
        return False
    return True


def build_bucket_latest_commit_map(git_bin: str, bucket_dir: Path, since: datetime) -> dict[str, datetime] | None:
    """Map relative POSIX manifest paths to their latest commit timestamp in a single git log call."""
    if not (bucket_dir / ".git").exists():
        return None

    result = run_command(
        [
            git_bin,
            "log",
            f"--since={since.isoformat()}",
            "--format=COMMIT|%cI",
            "--name-only",
        ],
        cwd=bucket_dir,
        check=False,
    )
    if result.returncode != 0:
        return None

    latest_dates: dict[str, datetime] = {}
    current_date: datetime | None = None

    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("COMMIT|"):
            current_date = datetime.fromisoformat(line.split("|", 1)[1]).astimezone(UTC)
        elif current_date is not None and line not in latest_dates:
            # git log outputs newest commits first, so the first occurrence is the latest commit
            latest_dates[line] = current_date

    return latest_dates


def find_installed_metadata_paths(current_dir: Path) -> tuple[Path, Path] | None:
    """Locate Scoop's install and manifest JSON files (supports both legacy and modern filenames)."""
    pairs = [
        (current_dir / "scoop-install.json", current_dir / "scoop-manifest.json"),
        (current_dir / "install.json", current_dir / "manifest.json"),
    ]
    for install_path, manifest_path in pairs:
        if install_path.is_file() and manifest_path.is_file():
            return install_path, manifest_path
    return None


def read_installed_version(app_dir: Path) -> str | None:
    """Read the currently linked version of an installed Scoop app."""
    metadata_paths = find_installed_metadata_paths(app_dir / "current")
    if metadata_paths is None:
        return None
    try:
        manifest = json.loads(metadata_paths[1].read_text(encoding="utf-8"))
        version = manifest.get("version")
        return version if isinstance(version, str) else None
    except (OSError, json.JSONDecodeError):
        return None


def restore_bucket_binding(app_dir: Path, bucket_name: str) -> bool:
    """Restore the 'bucket' field in Scoop's install metadata after installing from a local manifest."""
    metadata_paths = find_installed_metadata_paths(app_dir / "current")
    if metadata_paths is None:
        logger.warning("[yellow]Could not restore bucket binding for '%s': metadata not found.[/yellow]", app_dir.name)
        return False

    install_path = metadata_paths[0]
    try:
        install_info = json.loads(install_path.read_text(encoding="utf-8"))
        if not isinstance(install_info, dict):
            return False
        install_info.pop("url", None)
        install_info["bucket"] = bucket_name
        install_path.write_text(json.dumps(install_info, indent=4) + "\n", encoding="utf-8")
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[yellow]Failed to restore bucket binding in %s: %s[/yellow]", install_path, exc)
        return False

    logger.debug("Restored bucket binding '%s' in %s.", bucket_name, install_path)
    return True


def find_manifest_path(bucket_dir: Path, app_name: str) -> Path | None:
    """Locate the manifest JSON file inside a Scoop bucket with its exact on-disk casing."""
    candidates = [
        bucket_dir / "bucket" / f"{app_name}.json",
        bucket_dir / f"{app_name}.json",
    ]
    for path in candidates:
        if path.is_file():
            return path.resolve()
    return None


def get_git_commit_date(git_bin: str, bucket_dir: Path, manifest_rel: Path) -> datetime | None:
    """Return the UTC committer timestamp of the latest commit touching the manifest."""
    if not (bucket_dir / ".git").exists():
        return None

    result = run_command(
        [git_bin, "log", "-1", "--format=%cI", "--", manifest_rel.as_posix()],
        cwd=bucket_dir,
        check=False,
    )
    output = result.stdout.strip()
    if result.returncode != 0 or not output:
        return None

    return datetime.fromisoformat(output).astimezone(UTC)


def get_version_commit_date(
    git_bin: str,
    bucket_dir: Path,
    manifest_rel: Path,
    version: str,
    since: datetime,
) -> datetime | None:
    """Find the commit date when a specific version was introduced after 'since'."""
    if not (bucket_dir / ".git").exists():
        return None

    result = run_command(
        [
            git_bin,
            "log",
            f"--since={since.isoformat()}",
            "-p",
            "--format=COMMIT|%cI",
            "--",
            manifest_rel.as_posix(),
        ],
        cwd=bucket_dir,
        check=False,
    )
    if result.returncode != 0 or not result.stdout:
        return None

    added_pattern = re.compile(rf'^\+\s*"version":\s*"{re.escape(version)}"')
    current_date: datetime | None = None

    for line in result.stdout.splitlines():
        if line.startswith("COMMIT|"):
            current_date = datetime.fromisoformat(line.split("|", 1)[1]).astimezone(UTC)
        elif current_date is not None and added_pattern.match(line):
            return current_date

    return None


def get_manifest_at_commit(git_bin: str, bucket_dir: Path, commit_hash: str, manifest_rel: Path) -> str | None:
    """Read the raw manifest JSON content from a specific Git commit."""
    result = run_command(
        [git_bin, "show", f"{commit_hash}:{manifest_rel.as_posix()}"],
        cwd=bucket_dir,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return result.stdout


def get_latest_eligible_version(
    git_bin: str,
    bucket_dir: Path,
    manifest_rel: Path,
    cutoff: datetime,
) -> tuple[str, str, datetime] | None:
    """Find the newest manifest commit at or before cutoff, returning (version, commit_hash, commit_date)."""
    if not (bucket_dir / ".git").exists():
        return None

    result = run_command(
        [
            git_bin,
            "log",
            "-1",
            f"--before={cutoff.isoformat()}",
            "--format=%H|%cI",
            "--",
            manifest_rel.as_posix(),
        ],
        cwd=bucket_dir,
        check=False,
    )
    output = result.stdout.strip()
    if result.returncode != 0 or "|" not in output:
        return None

    commit_hash, date_str = output.split("|", 1)
    commit_date = datetime.fromisoformat(date_str).astimezone(UTC)
    if commit_date > cutoff:
        return None

    raw_manifest = get_manifest_at_commit(git_bin, bucket_dir, commit_hash, manifest_rel)
    if raw_manifest is None:
        return None

    try:
        manifest = json.loads(raw_manifest)
    except json.JSONDecodeError:
        return None

    version = manifest.get("version")
    if not isinstance(version, str) or not version:
        return None

    return version, commit_hash, commit_date


def install_intermediate_version(
    scoop_bin: str,
    plan: PlannedUpgrade,
) -> subprocess.CompletedProcess[str]:
    """Install a specific historical bucket version (or reset if already present locally)."""
    app = plan.app
    target_dir = app.app_dir / plan.target_version
    if target_dir.is_dir():
        logger.debug("Version %s for '%s' already exists locally; using 'scoop reset'.", plan.target_version, app.name)
        return run_command([scoop_bin, "reset", f"{app.name}@{plan.target_version}"], check=False)

    return run_command([scoop_bin, "install", f"{app.bucket_name}/{app.name}@{plan.target_version}"], check=False)


def extract_scoop_failure_hint(stdout: str, stderr: str) -> str:
    """Extract a concise human-readable reason from Scoop's output when an action did not complete."""
    output_lines = [line.strip() for line in (stdout + "\n" + stderr).splitlines() if line.strip()]
    hint = next(
        (
            line
            for line in output_lines
            if any(k in line.lower() for k in ("running", "in use", "error", "warn", "denied", "failed", "cannot"))
        ),
        None,
    )
    if hint:
        return hint
    return "binary likely in use or locked by Windows"


def print_plan_table(actions: list[PackageAction], dry_run: bool) -> None:
    """Render the execution plan table before applying changes."""
    if not actions:
        logger.info("[green]All packages are up to date and satisfy the cooldown.[/green]")
        return

    title = "Scoop Cooldown Plan (Dry-Run)" if dry_run else "Scoop Cooldown Plan"
    table = Table(
        title=title,
        box=box.SIMPLE_HEAVY,
        header_style="bold cyan",
        show_edge=False,
    )
    table.add_column("Package", style="bold")
    table.add_column("Installed", style="yellow")
    table.add_column("Target", style="green")
    table.add_column("Action")
    table.add_column("Age", justify="right")
    table.add_column("Note", style="dim")

    action_styles = {
        "upgrade": "[green]upgrade[/green]",
        "too-new": "[yellow]too new[/yellow]",
        "cooldown": "[dim]skip (cooldown)[/dim]",
    }

    for item in actions:
        table.add_row(
            item.name,
            item.installed_version,
            item.target_version,
            action_styles.get(item.action, item.action),
            item.age,
            item.note,
        )

    console.print()
    console.print(table)
    console.print()


def print_results_table(results: list[ExecutionResult]) -> None:
    """Render a summary table of the actual execution outcomes."""
    if not results:
        return

    table = Table(
        title="Scoop Cooldown Results",
        box=box.SIMPLE_HEAVY,
        header_style="bold cyan",
        show_edge=False,
    )
    table.add_column("Package", style="bold")
    table.add_column("Previous", style="dim")
    table.add_column("Target")
    table.add_column("Actual")
    table.add_column("Status")
    table.add_column("Details")

    for res in results:
        if res.status == "success":
            actual_cell = f"[green]{res.actual_version}[/green]"
            status_cell = "[bold green]OK[/bold green]"
            detail_cell = f"[dim]{res.detail}[/dim]" if res.detail else ""
        elif res.status == "unchanged":
            actual_cell = f"[bold yellow]{res.actual_version}[/bold yellow]"
            status_cell = "[bold yellow]UNCHANGED[/bold yellow]"
            detail_cell = f"[yellow]{res.detail}[/yellow]"
        else:
            actual_cell = f"[bold red]{res.actual_version}[/bold red]"
            status_cell = "[bold red]FAILED[/bold red]"
            detail_cell = f"[red]{res.detail}[/red]"

        table.add_row(
            res.name,
            res.previous_version,
            res.target_version,
            actual_cell,
            status_cell,
            detail_cell,
        )

    console.print()
    console.print(table)
    console.print()


def main() -> int:
    app_version = get_version()
    parser = argparse.ArgumentParser(
        prog="scoop-cooldown",
        description="Update Scoop packages only if their bucket manifest meets a minimum age cooldown.",
    )
    parser.add_argument(
        "-c",
        "--cooldown",
        type=parse_duration,
        default=parse_duration("3d"),
        help="Minimum manifest age before updating (e.g., 12h, 3d, 1w). Default: 3d.",
    )
    parser.add_argument(
        "--refresh-interval",
        type=parse_duration,
        default=parse_duration("1h"),
        help="Minimum time between 'scoop update' runs (e.g., 30m, 1h, 0h to always refresh). Default: 1h.",
    )
    parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Show which packages would be updated without making changes.",
    )
    parser.add_argument(
        "--no-refresh",
        action="store_true",
        help="Skip running 'scoop update' completely before checking package ages.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {app_version}",
    )

    args = parser.parse_args()
    setup_logging(args.verbose)
    logger.info("scoop-cooldown [bold]%s[/bold]", app_version)

    scoop_bin = shutil.which("scoop")
    git_bin = shutil.which("git")

    if not scoop_bin:
        logger.error("[red]Could not find 'scoop' in PATH.[/red]")
        return 1
    if not git_bin:
        logger.error("[red]Could not find 'git' in PATH.[/red]")
        return 1

    scoop_root = get_scoop_root()
    apps_dir = scoop_root / "apps"
    buckets_dir = scoop_root / "buckets"

    if not apps_dir.is_dir() or not buckets_dir.is_dir():
        logger.error("[red]Invalid Scoop directory structure at %s[/red]", scoop_root)
        return 1

    now = datetime.now(UTC)
    if not args.no_refresh and should_refresh_buckets(buckets_dir, args.refresh_interval, now):
        logger.info("[cyan]Refreshing Scoop and buckets...[/cyan]")
        refresh_res = run_command([scoop_bin, "update"], check=False)
        if refresh_res.returncode != 0:
            logger.error("[red]Failed to run 'scoop update':[/red]\n%s", refresh_res.stderr.strip())
            return 1
        now = datetime.now(UTC)

    cutoff = now - args.cooldown
    logger.info(
        "Cooldown active: [bold]%s[/bold] (cutoff: %s UTC)",
        format_age(args.cooldown),
        cutoff.strftime("%Y-%m-%d %H:%M"),
    )

    # 1. Collect all installed apps and their manifest metadata (fast filesystem I/O)
    candidates: list[AppCandidate] = []
    for app_dir in sorted(apps_dir.iterdir()):
        if not app_dir.is_dir() or app_dir.name == "scoop":
            continue

        app_name = app_dir.name
        current_dir = app_dir / "current"
        metadata_paths = find_installed_metadata_paths(current_dir)

        if metadata_paths is None:
            logger.warning(
                "[yellow]Skipping '%s': missing install/manifest metadata in %s.[/yellow]",
                app_name,
                current_dir,
            )
            continue

        install_json_path, installed_manifest_path = metadata_paths

        try:
            install_info = json.loads(install_json_path.read_text(encoding="utf-8"))
            installed_manifest = json.loads(installed_manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[yellow]Could not read metadata for '%s': %s[/yellow]", app_name, exc)
            continue

        bucket_name = install_info.get("bucket")
        installed_version = installed_manifest.get("version")
        is_held = bool(install_info.get("hold", False))

        if not bucket_name:
            logger.warning("[yellow]Skipping '%s': installed from non-bucket source (URL/local).[/yellow]", app_name)
            continue

        bucket_dir = buckets_dir / bucket_name
        bucket_manifest_path = find_manifest_path(bucket_dir, app_name)
        if not bucket_manifest_path:
            logger.warning("[yellow]Skipping '%s': manifest not found in bucket '%s'.[/yellow]", app_name, bucket_name)
            continue

        try:
            bucket_manifest = json.loads(bucket_manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[yellow]Could not read bucket manifest for '%s': %s[/yellow]", app_name, exc)
            continue

        latest_version = bucket_manifest.get("version")
        manifest_rel = bucket_manifest_path.relative_to(bucket_dir.resolve())

        candidates.append(
            AppCandidate(
                name=app_name,
                app_dir=app_dir,
                bucket_name=bucket_name,
                bucket_dir=bucket_dir,
                manifest_rel=manifest_rel,
                installed_version=installed_version,
                latest_version=latest_version,
                is_held=is_held,
            )
        )

    # 2. Batch-fetch recent commit timestamps per bucket in parallel (1 git call per bucket!)
    unique_buckets = {c.bucket_name: c.bucket_dir for c in candidates}
    since_window = cutoff - timedelta(days=1)
    bucket_commit_maps: dict[str, dict[str, datetime] | None] = {}

    # Check if the Git bucket histories are deep enough to safely apply the cooldown duration.
    for bucket_name, b_dir in unique_buckets.items():
        oldest_date = get_shallow_oldest_commit_date(git_bin, b_dir)
        if oldest_date is None:
            logger.debug("Bucket '%s': full clone (unbounded Git history).", bucket_name)
            continue

        available_span = format_age(now - oldest_date)
        logger.debug(
            "Bucket '%s': shallow clone, oldest commit at %s UTC (%s ago).",
            bucket_name,
            oldest_date.strftime("%Y-%m-%d %H:%M"),
            available_span,
        )

        if oldest_date > cutoff:
            logger.error(
                "[red]Bucket '%s' is a shallow clone whose Git history only goes back %s "
                "(requested cooldown: %s). Use a smaller --cooldown or unshallow the bucket.[/red]",
                bucket_name,
                available_span,
                format_age(args.cooldown),
            )
            return 1

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(unique_buckets)))) as pool:
        futures = {
            bucket_name: pool.submit(build_bucket_latest_commit_map, git_bin, b_dir, since_window)
            for bucket_name, b_dir in unique_buckets.items()
        }
        for bucket_name, future in futures.items():
            bucket_commit_maps[bucket_name] = future.result()

    # 3. Evaluate each candidate (only invoking per-file git log when actually needed)
    def evaluate_candidate(app: AppCandidate) -> tuple[PackageAction | None, PlannedUpgrade | None]:
        commit_map = bucket_commit_maps.get(app.bucket_name)
        if commit_map is None:
            logger.warning(
                "[yellow]Skipping '%s': bucket '%s' has no Git history.[/yellow]",
                app.name,
                app.bucket_name,
            )
            return None, None

        rel_posix = app.manifest_rel.as_posix()
        latest_commit_date = commit_map.get(rel_posix)

        # If not touched within since_window, it is guaranteed older than cutoff!
        # Only query exact date if an update is available (so we can display accurate age).
        if latest_commit_date is None and app.installed_version != app.latest_version:
            latest_commit_date = get_git_commit_date(git_bin, app.bucket_dir, app.manifest_rel)

        installed_date: datetime | None = None

        # Check if installed version itself is newer than cooldown (only possible if manifest was touched after cutoff)
        if latest_commit_date is not None and latest_commit_date > cutoff:
            if app.installed_version == app.latest_version:
                installed_date = latest_commit_date
            else:
                installed_date = get_version_commit_date(
                    git_bin, app.bucket_dir, app.manifest_rel, app.installed_version, since=cutoff
                )

            if installed_date and installed_date > cutoff:
                installed_age = format_age(now - installed_date)
                target = app.latest_version if app.installed_version != app.latest_version else "-"

                return (
                    PackageAction(
                        name=app.name,
                        installed_version=app.installed_version,
                        target_version=target,
                        action="too-new",
                        age=installed_age,
                    ),
                    None,
                )

        if app.installed_version == app.latest_version:
            logger.debug("Skipping '%s': already at latest version (%s).", app.name, app.installed_version)
            return None, None

        if app.is_held:
            logger.debug("Skipping '%s': package is held.", app.name)
            return None, None

        if latest_commit_date is None:
            logger.warning(
                "[yellow]Skipping '%s': no Git commit date found for manifest.[/yellow]",
                app.name,
            )
            return None, None

        latest_age = format_age(now - latest_commit_date)
        if latest_commit_date <= cutoff:
            return (
                PackageAction(
                    name=app.name,
                    installed_version=app.installed_version,
                    target_version=app.latest_version,
                    action="upgrade",
                    age=latest_age,
                ),
                PlannedUpgrade(app=app, target_version=app.latest_version),
            )

        # Latest version is still in cooldown; check if an intermediate version before cutoff is eligible
        eligible = get_latest_eligible_version(git_bin, app.bucket_dir, app.manifest_rel, cutoff)
        if eligible is not None:
            eligible_version, eligible_commit, eligible_date = eligible
            logger.debug(
                "Candidate '%s': latest pre-cutoff version is %s (commit %s, %s ago).",
                app.name,
                eligible_version,
                eligible_commit[:8],
                format_age(now - eligible_date),
            )
            is_newer_than_installed = installed_date is None or eligible_date > installed_date
            if (
                eligible_version != app.installed_version
                and eligible_version != app.latest_version
                and is_newer_than_installed
            ):
                return (
                    PackageAction(
                        name=app.name,
                        installed_version=app.installed_version,
                        target_version=eligible_version,
                        action="upgrade",
                        age=format_age(now - eligible_date),
                        note=f"latest: {app.latest_version} in cooldown",
                    ),
                    PlannedUpgrade(
                        app=app,
                        target_version=eligible_version,
                        target_commit=eligible_commit,
                    ),
                )

        return (
            PackageAction(
                name=app.name,
                installed_version=app.installed_version,
                target_version=app.latest_version,
                action="cooldown",
                age=latest_age,
            ),
            None,
        )

    plan_actions: list[PackageAction] = []
    to_update: list[PlannedUpgrade] = []

    with ThreadPoolExecutor(max_workers=8) as pool:
        for action, planned_upgrade in pool.map(evaluate_candidate, candidates):
            if action is not None:
                plan_actions.append(action)
            if planned_upgrade is not None:
                to_update.append(planned_upgrade)

    print_plan_table(plan_actions, dry_run=args.dry_run)

    if args.dry_run:
        return 0

    execution_results: list[ExecutionResult] = []
    had_failures = False

    for plan in to_update:
        app = plan.app
        if plan.target_commit is None:
            logger.info("Updating [bold]%s[/bold]...", app.name)
            res = run_command([scoop_bin, "update", app.name], check=False)
        else:
            logger.info(
                "Updating [bold]%s[/bold] to intermediate version [bold]%s[/bold]...", app.name, plan.target_version
            )
            res = install_intermediate_version(scoop_bin, plan)

        actual_version = read_installed_version(app.app_dir) or app.installed_version

        if res.returncode != 0:
            had_failures = True
            err_msg = (res.stderr.strip() or res.stdout.strip() or "unknown error").splitlines()[-1]
            logger.error("[red]Failed to update '%s':[/red]\n%s", app.name, err_msg)
            execution_results.append(
                ExecutionResult(
                    name=app.name,
                    previous_version=app.installed_version,
                    target_version=plan.target_version,
                    actual_version=actual_version,
                    status="failed",
                    detail=err_msg,
                )
            )
        elif actual_version != plan.target_version:
            had_failures = True
            hint = extract_scoop_failure_hint(res.stdout, res.stderr)
            logger.warning(
                "[yellow]Update of '%s' did not complete (still at %s): %s[/yellow]",
                app.name,
                actual_version,
                hint,
            )
            execution_results.append(
                ExecutionResult(
                    name=app.name,
                    previous_version=app.installed_version,
                    target_version=plan.target_version,
                    actual_version=actual_version,
                    status="unchanged",
                    detail=hint,
                )
            )
        else:
            if plan.target_commit is not None:
                restore_bucket_binding(app.app_dir, app.bucket_name)
            logger.info("[green]Updated '%s' successfully.[/green]", app.name)
            execution_results.append(
                ExecutionResult(
                    name=app.name,
                    previous_version=app.installed_version,
                    target_version=plan.target_version,
                    actual_version=actual_version,
                    status="success",
                )
            )

    print_results_table(execution_results)
    return 1 if had_failures else 0


if __name__ == "__main__":
    sys.exit(main())
