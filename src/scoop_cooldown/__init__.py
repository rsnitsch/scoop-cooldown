#!/usr/bin/env python3
import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import typing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from rich import box
from rich.console import Console
from rich.highlighter import ReprHighlighter
from rich.logging import RichHandler
from rich.table import Table

logger = logging.getLogger(__name__)
console = Console()

DURATION_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)([hdw])$", re.IGNORECASE)


@dataclass(slots=True)
class PackageAction:
    """Represents the evaluated state and planned action for a Scoop package."""

    name: str
    installed_version: str
    target_version: str
    action: str  # "upgrade", "downgrade", "cooldown", "downgrade-available"
    age: str
    note: str = ""


class CooldownHighlighter(ReprHighlighter):
    """Extend Rich's ReprHighlighter to match duration tokens like '3d', '3.5d', or '12h'."""

    highlights: typing.ClassVar = [
        *ReprHighlighter.highlights,
        r"(?P<number>(?<!\w)\d+(?:\.\d+)?[hdw]\b)",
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


def run_command(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run an external command and return the completed process."""
    logger.debug("Running command: %s (cwd=%s)", " ".join(cmd), cwd)
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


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


def get_version_commit_date(git_bin: str, bucket_dir: Path, manifest_rel: Path, version: str) -> datetime | None:
    """Find the commit date when a specific version string was introduced in the manifest."""
    if not (bucket_dir / ".git").exists():
        return None

    search_term = f'"version": "{version}"'
    result = run_command(
        [git_bin, "log", "-1", "-S", search_term, "--format=%cI", "--", manifest_rel.as_posix()],
        cwd=bucket_dir,
        check=False,
    )
    output = result.stdout.strip()
    if result.returncode != 0 or not output:
        return None

    return datetime.fromisoformat(output).astimezone(UTC)


def find_last_eligible_version(git_bin: str, bucket_dir: Path, manifest_rel: Path, cutoff: datetime) -> str | None:
    """Find the most recent manifest version committed at or before the cutoff timestamp."""
    if not (bucket_dir / ".git").exists():
        return None

    result = run_command(
        [
            git_bin,
            "log",
            "-1",
            f"--before={cutoff.isoformat()}",
            "--format=%H",
            "--",
            manifest_rel.as_posix(),
        ],
        cwd=bucket_dir,
        check=False,
    )
    commit_hash = result.stdout.strip()
    if result.returncode != 0 or not commit_hash:
        return None

    show_result = run_command(
        [git_bin, "show", f"{commit_hash}:{manifest_rel.as_posix()}"],
        cwd=bucket_dir,
        check=False,
    )
    if show_result.returncode != 0:
        return None

    try:
        manifest_data = json.loads(show_result.stdout)
        return manifest_data.get("version")
    except json.JSONDecodeError:
        return None


def print_summary_table(actions: list[PackageAction], dry_run: bool) -> None:
    """Render a clean summary table of all relevant package actions."""
    if not actions:
        logger.info("[green]All packages are up to date and satisfy the cooldown.[/green]")
        return

    table = Table(
        title="Scoop Cooldown Summary" + (" (Dry-Run)" if dry_run else ""),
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
        "downgrade": "[magenta]downgrade[/magenta]",
        "downgrade-available": "[yellow]too new (keep)[/yellow]",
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


def main() -> int:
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
        "--dry-run",
        "-n",
        action="store_true",
        help="Show which packages would be updated or downgraded without making changes.",
    )
    parser.add_argument(
        "--no-refresh",
        action="store_true",
        help="Skip running 'scoop update' before checking package ages.",
    )
    parser.add_argument(
        "--downgrade",
        action="store_true",
        help="Downgrade installed packages that are newer than the cooldown (requires local version).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )

    args = parser.parse_args()
    setup_logging(args.verbose)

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

    if not args.no_refresh:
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

    summary_actions: list[PackageAction] = []
    to_update: list[str] = []
    to_downgrade: list[tuple[str, str]] = []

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
        latest_commit_date = get_git_commit_date(git_bin, bucket_dir, manifest_rel)

        if latest_commit_date is None:
            logger.warning(
                "[yellow]Skipping '%s': bucket '%s' has no Git history for this manifest.[/yellow]",
                app_name,
                bucket_name,
            )
            continue

        # 1. Check if the currently installed version itself violates the cooldown
        if installed_version == latest_version:
            installed_date = latest_commit_date
        else:
            installed_date = get_version_commit_date(git_bin, bucket_dir, manifest_rel, installed_version)

        installed_too_new = False
        if installed_date and installed_date > cutoff:
            target_version = find_last_eligible_version(git_bin, bucket_dir, manifest_rel, cutoff)
            # Only treat as too new if an older version actually existed before the cutoff
            if target_version != installed_version:
                installed_too_new = True
                installed_age = format_age(now - installed_date)
                extra_note = ""
                if installed_version != latest_version:
                    extra_note = f" (next: {latest_version} in cooldown)"

                if args.downgrade:
                    if not target_version:
                        summary_actions.append(
                            PackageAction(
                                name=app_name,
                                installed_version=installed_version,
                                target_version="-",
                                action="downgrade-available",
                                age=installed_age,
                                note="no older version in git history" + extra_note,
                            )
                        )
                    elif (app_dir / target_version).is_dir():
                        to_downgrade.append((app_name, target_version))
                        summary_actions.append(
                            PackageAction(
                                name=app_name,
                                installed_version=installed_version,
                                target_version=target_version,
                                action="downgrade",
                                age=installed_age,
                                note="local version available" + extra_note,
                            )
                        )
                    else:
                        summary_actions.append(
                            PackageAction(
                                name=app_name,
                                installed_version=installed_version,
                                target_version=target_version,
                                action="downgrade-available",
                                age=installed_age,
                                note="target not installed locally" + extra_note,
                            )
                        )
                else:
                    note = f"eligible: {target_version}" if target_version else "newer than cooldown"
                    summary_actions.append(
                        PackageAction(
                            name=app_name,
                            installed_version=installed_version,
                            target_version=target_version or "-",
                            action="downgrade-available",
                            age=installed_age,
                            note=note + extra_note,
                        )
                    )

        # 2. Check if an update is available and eligible
        if installed_version == latest_version or installed_too_new:
            logger.debug("Skipping update check for '%s'.", app_name)
            continue

        if is_held:
            logger.debug("Skipping '%s': package is held.", app_name)
            continue

        latest_age = format_age(now - latest_commit_date)
        if latest_commit_date <= cutoff:
            to_update.append(app_name)
            summary_actions.append(
                PackageAction(
                    name=app_name,
                    installed_version=installed_version,
                    target_version=latest_version,
                    action="upgrade",
                    age=latest_age,
                )
            )
        else:
            summary_actions.append(
                PackageAction(
                    name=app_name,
                    installed_version=installed_version,
                    target_version=latest_version,
                    action="cooldown",
                    age=latest_age,
                )
            )

    print_summary_table(summary_actions, dry_run=args.dry_run)

    if args.dry_run:
        return 0

    for app_name, target_version in to_downgrade:
        logger.info("Downgrading [bold]%s[/bold] to %s...", app_name, target_version)
        res = run_command([scoop_bin, "reset", f"{app_name}@{target_version}"], check=False)
        if res.returncode != 0:
            logger.error("[red]Downgrade failed for '%s':[/red]\n%s", app_name, res.stderr.strip())
        else:
            logger.info("[green]Downgraded '%s' to %s.[/green]", app_name, target_version)

    for app_name in to_update:
        logger.info("Updating [bold]%s[/bold]...", app_name)
        res = run_command([scoop_bin, "update", app_name], check=False)
        if res.returncode != 0:
            logger.error("[red]Failed to update '%s':[/red]\n%s", app_name, res.stderr.strip())
        else:
            logger.info("[green]Updated '%s' successfully.[/green]", app_name)

    return 0


if __name__ == "__main__":
    sys.exit(main())
