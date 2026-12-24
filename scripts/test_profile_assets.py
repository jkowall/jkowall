#!/usr/bin/env python3
"""Unit tests for the daily profile job, and checks on the README itself. No network."""

from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import generate_profile_assets as profile

SVG = "{http://www.w3.org/2000/svg}"
FIRST_DAY = date(2025, 12, 25)


def pull(repo: str, number: int, title: str, merged: str) -> dict:
    return {
        "repository_url": f"https://api.github.com/repos/jaegertracing/{repo}",
        "html_url": f"https://github.com/jaegertracing/{repo}/pull/{number}",
        "number": number,
        "title": title,
        "pull_request": {"merged_at": f"{merged}T12:00:00Z"},
    }


class PullRequestTests(unittest.TestCase):
    def test_titles_lose_their_prefix_and_issue_number(self) -> None:
        for title, plain in {
            "fix(search): keep the scroll position. Fixes #12": "Keep the scroll position",
            "[docs] add a `sampling` page (#34)": "Add a sampling page",
            "feat!: Drop Go 1.24": "Drop Go 1.24",
            "Render zero-duration traces": "Render zero-duration traces",
        }.items():
            self.assertEqual(profile.plain_title(title), plain)

    def test_titles_cannot_add_markdown_or_html(self) -> None:
        text = profile.markdown_text("a](https://evil.example) <img src=x> *b* _c_")
        self.assertEqual(re.findall(r"(?<!\\)[\[\]<>*_]", text), [])

    def test_latest_takes_the_newest_from_each_repository(self) -> None:
        items = [
            pull("jaeger", 1, "fix: older", "2026-12-01"),
            pull("documentation", 2, "docs: newest", "2026-12-20"),
            pull("documentation", 3, "docs: second newest", "2026-12-19"),
            pull("jaeger", 4, "fix: newer", "2026-12-13"),
        ]
        self.assertEqual([item["number"] for item in profile.latest(items, 2)], [2, 4])

    def test_latest_skips_housekeeping_and_other_repositories(self) -> None:
        items = [
            pull("jaeger-ui", 1, "fix(deps): Bump vite to 8.3.7", "2026-12-24"),
            pull("jaeger-ui", 2, "test(plexus): Cover ZoomManager behavior", "2026-12-23"),
            pull("jaeger", 3, "chore(demo): Remove hosted-demo operations", "2026-12-22"),
            pull("jaeger-demo", 4, "fix: Explain the restart annotation", "2026-12-21"),
            pull("jaeger", 5, "fix: Bound requests before decoding", "2026-12-01"),
        ]
        self.assertEqual([item["number"] for item in profile.latest(items, 1)], [5])
        with self.assertRaises(SystemExit):
            profile.latest(items, 2)

    def test_block_reads_as_written(self) -> None:
        wrote = {
            "total_count": 1295,
            "items": [
                pull("documentation", 1230, "fix(release): Show 2.20 as 2.20", "2026-12-20"),
                pull("jaeger", 10450, "fix(storage): Distinguish write errors", "2026-12-13"),
            ],
        }
        reviewed = {"total_count": 294, "items": [pull("jaeger-ui", 5089, "fix: render traces", "2026-12-24")]}
        self.assertEqual(
            profile.pulls_block(wrote, reviewed),
            "In the past year I got 1,295 Jaeger pull requests merged and reviewed 294 more,"
            " not counting dependency bots. The latest:\n\n"
            "- [Show 2.20 as 2.20](https://github.com/jaegertracing/documentation/pull/1230), merged December 20\n"
            "- [Distinguish write errors](https://github.com/jaegertracing/jaeger/pull/10450), merged December 13\n"
            "- [Render traces](https://github.com/jaegertracing/jaeger-ui/pull/5089), which I reviewed,"
            " merged December 24",
        )


class DiveTests(unittest.TestCase):
    def test_depths_average_four_whole_weeks(self) -> None:
        days = [1] * 7 * (profile.WEEKS + 3)
        self.assertEqual(profile.depths(days), [7.0] * profile.WEEKS)
        days[-1] += 28
        self.assertEqual(profile.depths(days)[-2:], [7.0, 14.0])

    def test_deepest_point_ends_on_the_last_day_of_its_week(self) -> None:
        depth = [1.0] * profile.WEEKS
        depth[47] = 276.0
        self.assertEqual(profile.deepest_point(depth, FIRST_DAY), (47, date(2026, 11, 25)))
        self.assertEqual(
            profile.dive_label(depth, FIRST_DAY),
            ("276 contributions a week", "in the four weeks to November 25"),
        )

    def test_grid_has_two_to_four_round_lines(self) -> None:
        for seabed, step in {4: 1, 9: 5, 36: 10, 40: 10, 41: 20, 355: 100, 581: 200, 1300: 500, 9999: 5000}.items():
            self.assertEqual(profile.grid_step(seabed), step, seabed)
        for seabed in range(4, 5000):
            self.assertIn(int(seabed / profile.grid_step(seabed)), (1, 2, 3, 4), seabed)

    def test_curve_stays_between_neighbouring_points(self) -> None:
        points = [(0, 5), (6, 5), (13, 90), (20, 10), (27, 10), (34, 60), (41, 61)]
        curves = re.findall(r"C[\d.-]+ ([\d.-]+) [\d.-]+ ([\d.-]+) [\d.-]+ [\d.-]+", profile.smooth_path(points))
        self.assertEqual(len(curves), len(points) - 1)
        for controls, (_, y1), (_, y2) in zip(curves, points, points[1:]):
            for y in map(float, controls):
                self.assertTrue(min(y1, y2) - 0.1 <= y <= max(y1, y2) + 0.1, (y1, y, y2))

    def test_label_stays_inside_the_picture_wherever_the_deepest_point_is(self) -> None:
        for size in (profile.WIDE, profile.PHONE):
            for week in (0, 20, profile.WEEKS - 1):
                depth = [0.0] * profile.WEEKS
                depth[week] = 1234.0
                svg = profile.dive_svg(depth, FIRST_DAY, size)
                self.assertNotIn("<script", svg)
                root = ET.fromstring(svg)
                marker = root.find(f".//{SVG}circle")
                amount, period = root.findall(f".//{SVG}g[@paint-order]/{SVG}text")
                self.assertEqual(amount.text, "1,234 contributions a week")
                self.assertGreater(float(amount.get("y")), float(marker.get("cy")) + size.font)
                self.assertLess(float(period.get("y")), size.height - size.bottom)
                half = len(period.text) * size.font * 0.26
                self.assertGreater(float(period.get("x")) - half, 0)
                self.assertLess(float(period.get("x")) + half, size.width)


class JobTests(unittest.TestCase):
    def test_fill_replaces_only_what_is_between_the_markers(self) -> None:
        text = "before\n<!-- latest -->\nold\n<!-- /latest -->\nafter\n"
        filled = profile.fill(text, "latest", "new")
        self.assertEqual(filled, "before\n<!-- latest -->\n\nnew\n\n<!-- /latest -->\nafter\n")
        self.assertEqual(profile.fill(filled, "latest", "new"), filled)
        for broken in ("", "<!-- latest -->", "<!-- /latest --><!-- latest -->"):
            with self.assertRaises(SystemExit):
                profile.fill(broken, "latest", "new")

    def test_calendar_with_missing_days_is_refused(self) -> None:
        def answer(skip: int) -> dict:
            start = FIRST_DAY - timedelta(weeks=3)
            days = [
                {"date": (start + timedelta(days=index)).isoformat(), "contributionCount": index}
                for index in range(7 * (profile.WEEKS + 3))
                if index != skip
            ]
            parts = {
                name: {"contributionCalendar": {"weeks": [{"contributionDays": part}]}}
                for name, part in (("before", days[:21]), ("year", days[21:]))
            }
            return {"data": {"user": parts}}

        with mock.patch.object(profile, "github_request", return_value=answer(-1)):
            self.assertEqual(profile.fetch_days("token", FIRST_DAY), list(range(385)))
        with mock.patch.object(profile, "github_request", return_value=answer(200)):
            with self.assertRaises(SystemExit):
                profile.fetch_days("token", FIRST_DAY)

    def test_partial_answers_are_retried_and_refusals_are_not(self) -> None:
        def body(value: dict) -> mock.MagicMock:
            response = mock.MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps(value).encode()
            return response

        partial, whole = body({"incomplete_results": True}), body({"total_count": 1})
        with mock.patch.object(profile.time, "sleep"), mock.patch.object(profile.urllib.request, "urlopen") as urlopen:
            urlopen.side_effect = [partial, whole]
            self.assertEqual(profile.github_request("https://api.github.com/x", None, "token"), {"total_count": 1})
            urlopen.side_effect = [partial, partial, partial]
            with self.assertRaises(SystemExit):
                profile.github_request("https://api.github.com/x", None, "token")
            urlopen.reset_mock()
            urlopen.side_effect = urllib.error.HTTPError("https://api.github.com/x", 422, "no", {}, io.BytesIO(b"no"))
            with self.assertRaises(SystemExit):
                profile.github_request("https://api.github.com/x", None, "token")
            self.assertEqual(urlopen.call_count, 1)

    def test_job_updates_everything_or_nothing(self) -> None:
        yesterday = "".join(f"<!-- {name} -->\nyesterday\n<!-- /{name} -->\n" for name in ("latest", "year"))
        pulls = {"total_count": 2, "items": [pull(repo, 1, "fix: today", "2026-12-24") for repo in profile.REPOS]}
        with tempfile.TemporaryDirectory() as folder:
            readme, assets = Path(folder) / "README.md", Path(folder) / "assets"
            readme.write_text(yesterday)
            assets.mkdir()
            (assets / "old-card.svg").write_text("<svg/>")
            with (
                mock.patch.multiple(profile, README=readme, ASSETS=assets, token=lambda: "token"),
                mock.patch.object(profile, "fetch_days", return_value=[1] * 385),
                mock.patch.object(profile, "fetch_pulls") as fetch_pulls,
                mock.patch("builtins.print"),
            ):
                fetch_pulls.side_effect = [pulls, SystemExit("GitHub API failed")]
                with self.assertRaises(SystemExit):
                    profile.main()
                self.assertEqual(readme.read_text(), yesterday)
                self.assertEqual([path.name for path in assets.iterdir()], ["old-card.svg"])

                fetch_pulls.side_effect = [pulls, pulls]
                profile.main()
            self.assertNotIn("yesterday", readme.read_text())
            self.assertEqual(sorted(path.name for path in assets.iterdir()), ["year-phone.svg", "year.svg"])


class ReadmeTests(unittest.TestCase):
    readme = profile.README.read_text(encoding="utf-8")

    def test_every_picture_is_a_file_in_the_repository(self) -> None:
        pictures = re.findall(r'(?:src|srcset)="([^"]+)"', self.readme)
        self.assertGreater(len(pictures), 10)
        for picture in pictures:
            self.assertTrue((profile.ROOT / picture).is_file(), picture)

    def test_every_picture_has_a_description(self) -> None:
        for tag in re.findall(r"<img[^>]*>", self.readme):
            self.assertRegex(tag, r'alt="[^"]+"')

    def test_markers_are_in_place(self) -> None:
        for name in ("latest", "year"):
            self.assertIn("\nkept\n", profile.fill(self.readme, name, "kept"))

    def test_no_em_dashes(self) -> None:
        self.assertNotIn("\u2014", self.readme)


if __name__ == "__main__":
    unittest.main()
