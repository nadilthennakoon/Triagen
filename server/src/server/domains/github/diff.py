"""Line locations in GitHub pull request patches."""

from __future__ import annotations

import re

from server.domains.github.schemas import GitHubFileChange

_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

PATCH_LINE_GUIDANCE = (
    "Use the numbers to the left of | as the new-file line numbers. Choose the exact "
    "lines showing the issue. Every line in an inline range must have a number. For a "
    "finding without a numbered location, set start_line and end_line to null."
)


def right_side_lines(file: GitHubFileChange) -> tuple[set[int], bool]:
    """Return addressable lines and whether the patch accounts for the whole change."""
    coordinates, complete = _right_side_coordinates(file)
    return set(coordinates.values()), complete


def range_on_right_side(lines: set[int], start: int, end: int) -> bool:
    return (
        1 <= start <= end
        and end - start < len(lines)
        and all(line in lines for line in range(start, end + 1))
    )


def numbered_patch(file: GitHubFileChange) -> str:
    """Label each commentable row with its line number in the head file."""
    coordinates, _ = _right_side_coordinates(file)
    return "\n".join(
        f"{coordinates.get(row, '')!s:>6} | {line}"
        for row, line in enumerate((file.patch or "").splitlines())
    )


def right_side_source(file: GitHubFileChange) -> dict[int, str]:
    """Return the head-file text GitHub provides for each commentable line."""
    patch_lines = (file.patch or "").splitlines()
    coordinates, _ = _right_side_coordinates(file)
    return {line: patch_lines[row][1:] for row, line in coordinates.items()}


def _right_side_coordinates(file: GitHubFileChange) -> tuple[dict[int, int], bool]:
    lines: dict[int, int] = {}
    old_remaining = new_remaining = additions = deletions = 0
    right_line = 0
    has_hunk = False
    for row, line in enumerate((file.patch or "").splitlines()):
        if hunk := _HUNK.match(line):
            if old_remaining or new_remaining:
                return lines, False
            old_count, new_start, new_count = hunk.groups()
            old_remaining = int(old_count) if old_count is not None else 1
            new_remaining = int(new_count) if new_count is not None else 1
            right_line = int(new_start)
            has_hunk = True
        elif line.startswith("\\ No newline at end of file"):
            continue
        elif line.startswith("-") and old_remaining > 0:
            old_remaining -= 1
            deletions += 1
        elif line.startswith("+") and new_remaining > 0:
            lines[row] = right_line
            right_line += 1
            new_remaining -= 1
            additions += 1
        elif line.startswith(" ") and old_remaining > 0 and new_remaining > 0:
            lines[row] = right_line
            right_line += 1
            old_remaining -= 1
            new_remaining -= 1
        else:
            return lines, False
    complete = (
        has_hunk
        and old_remaining == new_remaining == 0
        and additions == file.additions
        and deletions == file.deletions
    )
    return lines, complete
