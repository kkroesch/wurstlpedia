#!/usr/bin/env python3
"""Generate content/artikel/history.md from the repository's Git log."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

RECORD_SEP = "\x1e"
FIELD_SEP = "\x1f"


@dataclass(frozen=True)
class Commit:
    sha: str
    short_sha: str
    date: str         # YYYY-MM-DD
    author_date: str  # ISO 8601
    subject: str
    files: tuple[str, ...]


def run_git(*args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return res.stdout


def detect_github_repo_url() -> str | None:
    try:
        remote = run_git("remote", "get-url", "origin").strip()
    except subprocess.CalledProcessError:
        return None
    m = re.match(
        r"^(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)([^/]+/[^/]+?)(?:\.git)?/?$",
        remote,
    )
    return f"https://github.com/{m.group(1)}" if m else None


def repo_relative_path(path: Path) -> str | None:
    try:
        root = Path(run_git("rev-parse", "--show-toplevel").strip()).resolve()
        return path.resolve().relative_to(root).as_posix()
    except (subprocess.CalledProcessError, ValueError):
        return None


def get_commits(limit: int | None, no_merges: bool, exclude_file: str | None) -> list[Commit]:
    cmd = [
        "log",
        "--date=short",
        "--format=%x1e%H%x1f%h%x1f%ad%x1f%aI%x1f%s%x1f",
        "--name-only",
    ]
    if no_merges:
        cmd.append("--no-merges")
    if limit is not None:
        cmd.extend(["-n", str(limit)])

    raw = run_git(*cmd)
    commits: list[Commit] = []

    for chunk in raw.split(RECORD_SEP):
        if not chunk:
            continue
        # Nicht .strip() auf chunk aufrufen: Python wertet \x1f als Whitespace.
        parts = chunk.split(FIELD_SEP, 5)
        if len(parts) < 6:
            continue
        sha, short_sha, date, author_date, subject, files_block = parts
        files = tuple(line.strip() for line in files_block.splitlines() if line.strip())
        if exclude_file and files == (exclude_file,):
            continue
        commits.append(
            Commit(
                sha=sha.strip(),
                short_sha=short_sha.strip(),
                date=date.strip(),
                author_date=author_date.strip(),
                subject=" ".join(subject.split()),
                files=files,
            )
        )
    return commits


def md_escape(text: str) -> str:
    return text.replace("|", r"\|").replace("<", "&lt;").replace(">", "&gt;")


def format_files(files: tuple[str, ...]) -> str:
    if not files:
        return "—"
    if len(files) <= 2:
        return ", ".join(f"`{md_escape(f)}`" for f in files)
    return f"{len(files)} Dateien"


def render_markdown(commits: list[Commit], repo_url: str | None, title: str) -> str:
    lines = ["---", f"title: {json.dumps(title, ensure_ascii=False)}"]
    if commits:
        latest = commits[0].author_date
        lines.append(f"date: {latest}")
        lines.append(f"lastmod: {latest}")
    lines.extend([
        "draft: false",
        'description: "Chronologische Übersicht der Änderungen im Repository."',
        "---",
        "",
        "<!-- Automatisch erzeugt mit build_history.py – nicht manuell editieren. -->",
        "",
    ])

    if not commits:
        lines.extend(["Keine Commits gefunden.", ""])
        return "\n".join(lines)

    lines.append(
        f"Stand: **{commits[0].date}** ({len(commits)} Commits). "
        "Erzeugt aus der Git-Historie."
    )
    lines.append("")

    by_month: dict[str, list[Commit]] = defaultdict(list)
    for c in commits:
        by_month[c.date[:7]].append(c)

    for month in sorted(by_month.keys(), reverse=True):
        lines.extend([
            f"## {month}",
            "",
            "| Datum | Commit | Änderung | Dateien |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for c in by_month[month]:
            commit_cell = (
                f"[`{c.short_sha}`]({repo_url}/commit/{c.sha})"
                if repo_url
                else f"`{c.short_sha}`"
            )
            lines.append(
                f"| {c.date} | {commit_cell} | {md_escape(c.subject)} | {format_files(c.files)} |"
            )
        lines.append("")

    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Erzeugt eine Markdown-Versionsgeschichte aus git log.")
    ap.add_argument("--out", default="content/artikel/history/index.md", help="Zieldatei")
    ap.add_argument("--title", default="Versionsgeschichte", help="Artikeltitel im Frontmatter")
    ap.add_argument("--limit", type=int, default=None, help="Maximale Anzahl Commits")
    ap.add_argument("--repo-url", default=None, help="GitHub-URL für Commit-Links (leer = keine Links)")
    ap.add_argument("--no-merges", action="store_true", help="Merge-Commits auslassen")
    ap.add_argument("--include-self", action="store_true", help="Reine history.md-Commits mit anzeigen")
    args = ap.parse_args()

    out_path = Path(args.out)
    exclude = None if args.include_self else repo_relative_path(out_path)

    try:
        repo_url = args.repo_url if args.repo_url is not None else detect_github_repo_url()
        commits = get_commits(args.limit, args.no_merges, exclude)
    except subprocess.CalledProcessError as exc:
        print(f"git-Fehler: {exc.stderr.strip() or exc}", file=sys.stderr)
        return 1

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_markdown(commits, repo_url, args.title), encoding="utf-8")
    print(f"{out_path} aktualisiert ({len(commits)} Commits).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
