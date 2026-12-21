"""Prepare a dependency bump PR body from the checked-out Home Assistant Core tree."""

import argparse
import subprocess
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("current_version")
    parser.add_argument("new_version")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    template = Path(".github/PULL_REQUEST_TEMPLATE.md")
    lines = template.read_text(encoding="utf-8").split("\n")
    proposed = "## Proposed change"
    change_type = "## Type of change"
    dependency = "- [ ] Dependency upgrade"
    for anchor in (proposed, change_type, dependency):
        if lines.count(anchor) != 1:
            parser.exit(1, f"{template}: expected exactly one line matching {anchor!r}\n")

    type_index = lines.index(change_type)
    dependency_index = lines.index(dependency)
    if not lines.index(proposed) < type_index < dependency_index or any(
        line.startswith("## ") for line in lines[type_index + 1 : dependency_index]
    ):
        parser.exit(1, f"{template}: unexpected layout of the proposed change or dependency upgrade fields\n")

    summary = [
        f"Bump `victron-mqtt` from `{args.current_version}` to `{args.new_version}` for the `victron_gx` integration.",
        "",
        "Changes include:",
        "- Update `victron-mqtt` dependency version in `manifest.json` and requirements files",
    ]
    if subprocess.check_output(
        ["git", "diff", "--name-only", "HEAD", "--", "homeassistant/components/victron_gx/strings.json"]
    ):
        summary.append("- Update entity translations (`strings.json`) from latest topic definitions")
    summary.extend(
        [
            "",
            f"Changelog: https://github.com/tomer-w/victron_mqtt/compare/v{args.current_version}...v{args.new_version}",
        ]
    )

    lines[dependency_index] = "- [x] Dependency upgrade"
    insertion = lines.index(proposed) + 1
    lines[insertion:insertion] = ["", *summary, ""]
    args.output.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
