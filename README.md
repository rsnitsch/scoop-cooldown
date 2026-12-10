# scoop-cooldown <!-- omit from toc -->

[![GitHub Release](https://img.shields.io/github/v/release/rsnitsch/scoop-cooldown)](https://github.com/rsnitsch/scoop-cooldown/releases)
![Status: Alpha](https://img.shields.io/badge/status-alpha-orange.svg)
[![Python 3.12 | 3.13 | 3.14 | 3.15](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

`scoop update` with dependency cooldowns. Only updates Scoop packages whose bucket manifests have aged past a
configurable threshold, helping reduce exposure to newly published malicious or broken releases.

## Installation

Install globally via [uv](https://docs.astral.sh/uv/) (recommended so `uv` itself is not locked during self-updates):

```console
uv tool install git+https://github.com/rsnitsch/scoop-cooldown
```

Or install from a local clone:

```console
uv tool install .
```

## Usage

```console
# Update packages whose latest manifest is at least 3 days old (default)
scoop-cooldown

# Preview planned actions without modifying anything
scoop-cooldown --dry-run

# Enforce a 7-day cooldown and downgrade installed packages that are newer
scoop-cooldown -c 7d --downgrade
```

## Options

| Flag                            | Default | Description                                                                          |
| ------------------------------- | ------- | ------------------------------------------------------------------------------------ |
| `-c`, `--cooldown <duration>`   | `3d`    | Minimum manifest age before updating (`<number>[h\|d\|w]`, e.g. `12h`, `3d`, `1w`).  |
| `--refresh-interval <duration>` | `1h`    | Minimum time between `scoop update` runs (`0h` to always refresh).                   |
| `--no-refresh`                  | `false` | Skip running `scoop update` before checking package ages.                            |
| `--downgrade`                   | `false` | Reset installed packages newer than the cooldown to the last eligible local version. |
| `-n`, `--dry-run`               | `false` | Show the execution plan without applying any updates or downgrades.                  |
| `-v`, `--verbose`               | `false` | Enable debug logging.                                                                |

## Threat Model & Limitations

`scoop-cooldown` determines manifest age from the Git commit timestamps in your configured Scoop buckets. Consequently:

- **Trusted buckets:** Configured Scoop buckets and their maintainers are implicitly trusted. Git committer timestamps
  can be forged by anyone with push access to a bucket repository.
- **Upstream protection only:** This tool mitigates **upstream** supply-chain attacks (e.g., compromised vendor accounts
  or malicious upstream releases) by giving the community time to detect and yank bad versions before you install them.
  It does **not** protect against malicious or compromised bucket maintainers.

## License

[MIT](LICENSE)

<!--
This README was formatted with:
uvx --with mdformat-gfm --with mdformat-dollarmath mdformat --wrap 120 README.md
-->
