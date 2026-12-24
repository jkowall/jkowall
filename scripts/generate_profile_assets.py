#!/usr/bin/env python3
"""Refresh the parts of the profile README that change every day.

* The last year of GitHub contributions, drawn as a dive with the surface at
  the top: assets/year.svg, and assets/year-phone.svg for narrow screens.
* The latest Jaeger pull requests, between the "latest" markers in README.md.

.github/workflows/update-profile-stats.yml runs this daily. Everything is
fetched and drawn before anything is written, so when GitHub doesn't answer,
the job fails and yesterday's version stays. Only the standard library is
needed.

assets/ belongs to this script, which deletes any SVG there that it didn't
draw. Pictures made by hand go in art/, which it never touches.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
ASSETS = ROOT / "assets"
USER = "jkowall"

# Which pull requests to list. kowall.net uses the same rules.
ORG = "jaegertracing"
REPOS = frozenset({"jaeger", "jaeger-ui", "documentation"})
HIDDEN: frozenset[str] = frozenset()  # never list these, e.g. "jaeger-ui#5089"
HOUSEKEEPING = re.compile(r"^(chore|ci|test|build|style|refactor)\b|\bbump\b", re.IGNORECASE)
WROTE = f"author:{USER}"
# Reviewing a dependency bot's version bump doesn't count. kowall.net leaves out the same two.
REVIEWED = f"reviewed-by:{USER} -author:{USER} -author:renovate-bot -author:app/dependabot"

WEEKS = 52
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'Noto Sans', Helvetica, Arial, sans-serif"


# --- GitHub ---------------------------------------------------------------


def token() -> str:
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(key, "").strip()
        if value:
            return value.removeprefix("Bearer ").strip()
    completed = subprocess.run(
        ["gh", "auth", "token"],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def github_request(url: str, payload: dict | None, auth: str) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    headers = {
        "Authorization": f"Bearer {auth}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "jkowall-profile-readme",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    last_error = "unknown error"
    for attempt in range(3):
        if attempt:
            time.sleep(2**attempt)
        request = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                body = json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            last_error = f"HTTP {error.code}: {error.read().decode('utf-8', 'replace')[:800]}"
            if error.code not in (403, 429, 502, 503, 504):
                break
        except (urllib.error.URLError, TimeoutError) as error:
            last_error = str(error)
        else:
            if body.get("errors"):
                last_error = json.dumps(body["errors"])[:800]
            elif body.get("incomplete_results"):
                last_error = "the search gave a partial answer"
            else:
                return body
    raise SystemExit(f"GitHub API failed: {last_error}")


def fetch_days(auth: str, first_day: date) -> list[int]:
    """Contributions a day for 52 weeks from `first_day`, plus the three weeks before it.

    The three extra weeks give the first point of the dive a full four-week
    average. GitHub answers for at most a year at a time, so they are asked for
    separately.
    """
    before = first_day - timedelta(weeks=3)
    last_day = first_day + timedelta(weeks=WEEKS, days=-1)
    query = f"""
    query {{
      user(login: "{USER}") {{
        before: contributionsCollection(from: "{before}T00:00:00Z", to: "{first_day - timedelta(days=1)}T23:59:59Z") {{ ...days }}
        year: contributionsCollection(from: "{first_day}T00:00:00Z", to: "{last_day}T23:59:59Z") {{ ...days }}
      }}
    }}
    fragment days on ContributionsCollection {{
      contributionCalendar {{ weeks {{ contributionDays {{ date contributionCount }} }} }}
    }}
    """
    user = github_request("https://api.github.com/graphql", {"query": query}, auth)["data"]["user"]
    counts = {
        day["date"]: int(day["contributionCount"])
        for part in (user["before"], user["year"])
        for week in part["contributionCalendar"]["weeks"]
        for day in week["contributionDays"]
    }
    wanted = [(before + timedelta(days=index)).isoformat() for index in range(7 * (WEEKS + 3))]
    missing = [day for day in wanted if day not in counts]
    if missing:
        raise SystemExit(f"the contribution calendar is missing {len(missing)} days, from {missing[0]}")
    return [counts[day] for day in wanted]


def fetch_pulls(auth: str, today: date, who: str) -> dict:
    """Jaeger pull requests merged in the past year, most recently updated first."""
    since = today - timedelta(days=365)
    params = {
        "q": f"is:public is:pr org:{ORG} {who} merged:>={since}",
        "sort": "updated",
        "order": "desc",
        "per_page": 100,
    }
    url = "https://api.github.com/search/issues?" + urllib.parse.urlencode(params)
    return github_request(url, None, auth)


# --- Pull requests --------------------------------------------------------


def plain_title(title: str) -> str:
    """"fix(search): keep the scroll position. Fixes #12" -> "Keep the scroll position"."""
    text = re.sub(r"^\s*(\[[^\]]+\]|RFC\s*:|[a-z]+(\([^)]*\))?!?:)\s*", "", title, flags=re.IGNORECASE)
    text = re.sub(r"[.,]?\s*\(?(fixes|closes|resolves)?\s*#\d+\)?\s*$", "", text, flags=re.IGNORECASE)
    text = " ".join(text.replace("`", "").split())
    return text[:1].upper() + text[1:]


def markdown_text(text: str) -> str:
    """Other people write some of these titles, so none of it may act as Markdown or HTML."""
    return re.sub(r"([\\*_\[\]<>&~|$@#])", r"\\\1", text)


def repo_name(item: dict) -> str:
    return item["repository_url"].rsplit("/", 1)[-1]


def latest(items: list[dict], count: int) -> list[dict]:
    """The most recently merged pull requests worth listing, at most one from each repository."""
    newest: dict[str, dict] = {}
    for item in sorted(items, key=lambda item: item["pull_request"]["merged_at"], reverse=True):
        repo = repo_name(item)
        if repo not in REPOS or f"{repo}#{item['number']}" in HIDDEN or HOUSEKEEPING.search(item["title"]):
            continue
        newest.setdefault(repo, item)
    if len(newest) < count:
        raise SystemExit(f"GitHub returned pull requests from {len(newest)} repositories, expected {count}")
    return list(newest.values())[:count]


def pulls_block(wrote: dict, reviewed: dict) -> str:
    def row(item: dict, note: str = "") -> str:
        merged = date.fromisoformat(item["pull_request"]["merged_at"][:10])
        title = markdown_text(plain_title(item["title"]))
        return f"- [{title}]({item['html_url']}){note}, merged {long_date(merged)}"

    rows = [row(item) for item in latest(wrote["items"], 2)]
    rows += [row(item, ", which I reviewed") for item in latest(reviewed["items"], 1)]
    return (
        f"In the past year I got {wrote['total_count']:,} Jaeger pull requests merged"
        f" and reviewed {reviewed['total_count']:,} more, not counting dependency bots. The latest:\n\n"
        + "\n".join(rows)
    )


# --- The year as a dive ---------------------------------------------------


@dataclass(frozen=True)
class Layout:
    """Sizes in SVG units. The plot sits inside the four margins."""

    file: str
    width: int
    height: int
    left: int
    right: int
    top: int
    bottom: int
    font: int
    month_step: int  # label every month, or every third one


WIDE = Layout("year.svg", 846, 300, left=74, right=24, top=34, bottom=46, font=13, month_step=1)
PHONE = Layout("year-phone.svg", 480, 340, left=88, right=20, top=36, bottom=52, font=18, month_step=3)


def long_date(value: date) -> str:
    return f"{value:%B} {value.day}"


def depths(days: list[int]) -> list[float]:
    """Contributions a week, averaged over the four weeks that end with each week."""
    weeks = [sum(days[start : start + 7]) for start in range(0, len(days), 7)]
    return [sum(weeks[index : index + 4]) / 4 for index in range(len(weeks) - 3)]


def deepest_point(depth: list[float], first_day: date) -> tuple[int, date]:
    index = max(range(len(depth)), key=depth.__getitem__)
    return index, first_day + timedelta(days=7 * index + 6)


def grid_step(seabed: float) -> int:
    """The smallest round step that needs at most four lines below the surface."""
    power = 10 ** max(0, math.floor(math.log10(seabed / 4)))
    return next(step for step in (power, 2 * power, 5 * power, 10 * power) if step * 4 >= seabed)


def smooth_path(points: list[tuple[float, float]]) -> str:
    """A curve through every point that never goes past the values on either side of it."""
    slopes = [(y2 - y1) / (x2 - x1) for (x1, y1), (x2, y2) in zip(points, points[1:])]
    tangents = [slopes[0]]
    for before, after in zip(slopes, slopes[1:]):
        tangents.append(0 if before * after <= 0 else 2 * before * after / (before + after))
    tangents.append(slopes[-1])
    path = f"M{points[0][0]:.1f} {points[0][1]:.1f}"
    for index, ((x1, y1), (x2, y2)) in enumerate(zip(points, points[1:])):
        third = (x2 - x1) / 3
        path += (
            f"C{x1 + third:.1f} {y1 + tangents[index] * third:.1f}"
            f" {x2 - third:.1f} {y2 - tangents[index + 1] * third:.1f} {x2:.1f} {y2:.1f}"
        )
    return path


def dive_label(depth: list[float], first_day: date) -> tuple[str, str]:
    index, last_day = deepest_point(depth, first_day)
    return f"{round(depth[index]):,} contributions a week", f"in the four weeks to {long_date(last_day)}"


def dive_svg(depth: list[float], first_day: date, size: Layout) -> str:
    font, line_height = size.font, size.font * 1.35
    right_x, seabed_y = size.width - size.right, size.height - size.bottom
    plot_width, plot_height = right_x - size.left, seabed_y - size.top
    index, _ = deepest_point(depth, first_day)
    # Nothing is ever drawn below the deepest point, so its two-line label goes
    # there, and the seabed sits just deep enough to leave room for it.
    label_height = 1.6 * font + 1.6 * line_height
    seabed = max(depth[index], 4) * plot_height / (plot_height - label_height)

    def x_at(day: int) -> float:
        return size.left + plot_width * day / (7 * len(depth) - 1)

    def y_at(value: float) -> float:
        return size.top + plot_height * value / seabed

    marks = []
    for value in range(0, int(seabed) + 1, grid_step(seabed)):
        name, opacity = (f"{value:,}", 0.14) if value else ("Surface", 0.5)
        marks.append(
            f'<path d="M{size.left} {y_at(value):.1f}H{right_x}" stroke="#fff" stroke-opacity="{opacity}"/>'
            f'<text x="{size.left - 10}" y="{y_at(value) + font * 0.35:.1f}" text-anchor="end">{name}</text>'
        )
    for offset in range(7 * len(depth)):
        day = first_day + timedelta(days=offset)
        if day.day == 15 and (day.month - 1) % size.month_step == 0:
            marks.append(
                f'<text x="{x_at(offset):.1f}" y="{seabed_y + font * 1.75:.1f}" text-anchor="middle">{day:%b}</text>'
            )
    grid = "\n".join(marks)

    # Each point sits on the last day of its week. The first one is carried back to the left edge.
    points = [(x_at(7 * week + 6), y_at(value)) for week, value in enumerate(depth)]
    line = smooth_path([(x_at(0), points[0][1]), *points])

    amount, period = dive_label(depth, first_day)
    point_x, point_y = points[index]
    half = max(len(amount), len(period)) * font * 0.265
    label_x = min(max(point_x, size.left + half), right_x - half)
    amount_y = point_y + 1.6 * font

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size.width} {size.height}" width="{size.width}" height="{size.height}" role="img" aria-label="{dive_alt(depth, first_day)}">
<defs>
<linearGradient id="water" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#0d6176"/><stop offset=".3" stop-color="#07455a"/><stop offset="1" stop-color="#021722"/></linearGradient>
<linearGradient id="light" gradientUnits="userSpaceOnUse" x1="0" y1="{size.top}" x2="0" y2="{seabed_y}"><stop offset="0" stop-color="#8fe3ea" stop-opacity=".34"/><stop offset="1" stop-color="#8fe3ea" stop-opacity=".05"/></linearGradient>
</defs>
<rect width="{size.width}" height="{size.height}" rx="10" fill="url(#water)"/>
<g font-family="{FONT}" font-size="{font}" fill="#c5d5d8">
{grid}
<path d="{line}V{size.top}H{size.left}Z" fill="url(#light)"/>
<path d="{line}" fill="none" stroke="#f6f2e9" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>
<circle cx="{point_x:.1f}" cy="{point_y:.1f}" r="5.5" fill="#ff7a35" stroke="#04303f" stroke-width="2"/>
<g text-anchor="middle" stroke="#052c3b" stroke-width="4" stroke-linejoin="round" paint-order="stroke">
<text x="{label_x:.1f}" y="{amount_y:.1f}" font-weight="600" fill="#f6f2e9">{amount}</text>
<text x="{label_x:.1f}" y="{amount_y + line_height:.1f}">{period}</text>
</g>
</g>
</svg>
"""
    ET.fromstring(svg)  # Fail here rather than publish a picture that doesn't open.
    return svg


def dive_alt(depth: list[float], first_day: date) -> str:
    amount, period = dive_label(depth, first_day)
    return (
        "My GitHub contributions over the past year, drawn as a dive with the surface at the top."
        f" The deepest point is {amount}, {period}."
    )


def dive_block(depth: list[float], first_day: date) -> str:
    return f"""<p><picture>
<source media="(max-width: 600px)" srcset="assets/{PHONE.file}">
<img src="assets/{WIDE.file}" width="100%" alt="{dive_alt(depth, first_day)}">
</picture></p>"""


# --- README ---------------------------------------------------------------


def fill(text: str, name: str, block: str) -> str:
    """Put `block` between <!-- name --> and <!-- /name -->."""
    start, end = f"<!-- {name} -->", f"<!-- /{name} -->"
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) > text.index(end):
        raise SystemExit(f"README.md needs one {start} and one {end} after it")
    head, rest = text.split(start)
    return f"{head}{start}\n\n{block}\n\n{end}{rest.split(end)[1]}"


def main() -> None:
    auth = token()
    today = datetime.now(timezone.utc).date()
    first_day = today - timedelta(weeks=WEEKS)
    depth = depths(fetch_days(auth, first_day))
    wrote = fetch_pulls(auth, today, WROTE)
    reviewed = fetch_pulls(auth, today, REVIEWED)

    readme = fill(README.read_text(encoding="utf-8"), "latest", pulls_block(wrote, reviewed))
    readme = fill(readme, "year", dive_block(depth, first_day))
    files = {ASSETS / size.file: dive_svg(depth, first_day, size) for size in (WIDE, PHONE)}
    files[README] = readme

    ASSETS.mkdir(exist_ok=True)
    for path, text in files.items():
        path.write_text(text, encoding="utf-8")
    for path in ASSETS.glob("*.svg"):
        if path not in files:
            path.unlink()
    print(dive_alt(depth, first_day))
    print(f"{wrote['total_count']} pull requests merged, {reviewed['total_count']} reviewed")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
