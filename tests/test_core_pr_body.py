import subprocess
import sys
from pathlib import Path

import pytest

RENDER = Path(__file__).resolve().parents[1] / ".github/scripts/render_core_pr_body.py"
TEMPLATE = """## Proposed change
<!-- Core's instructions -->

## Type of change
- [ ] Dependency upgrade
- [ ] Future upstream option

## Checklist
- [ ] I tested this change.
"""


@pytest.fixture
def core(tmp_path: Path) -> Path:
    checkout = tmp_path / "core"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    template = checkout / ".github/PULL_REQUEST_TEMPLATE.md"
    template.parent.mkdir()
    template.write_text(TEMPLATE, encoding="utf-8")
    strings = checkout / "homeassistant/components/victron_gx/strings.json"
    strings.parent.mkdir(parents=True)
    strings.write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=checkout, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--no-gpg-sign",
            "-qm",
            "base",
        ],
        cwd=checkout,
        check=True,
    )
    return checkout


@pytest.mark.parametrize("strings_diff", ["unchanged", "unstaged", "staged"])
def test_renders_core_template_with_only_factual_changes(core: Path, tmp_path: Path, strings_diff: str) -> None:
    strings = core / "homeassistant/components/victron_gx/strings.json"
    if strings_diff != "unchanged":
        strings.write_text('{"new": "value"}\n', encoding="utf-8")
    if strings_diff == "staged":
        subprocess.run(["git", "add", str(strings)], cwd=core, check=True)
    output = tmp_path / "body.md"
    subprocess.run([sys.executable, str(RENDER), "1.0", "1.1", str(output)], cwd=core, check=True)

    body = output.read_text(encoding="utf-8")
    header, rest = body.split("<!-- Core's instructions -->")
    assert header.startswith("## Proposed change\n\nBump `victron-mqtt` from `1.0` to `1.1`")
    assert "dependency version in `manifest.json` and requirements files" in header
    assert "https://github.com/tomer-w/victron_mqtt/compare/v1.0...v1.1" in header
    assert header.count("`strings.json`") == (strings_diff != "unchanged")
    assert rest == TEMPLATE.split("<!-- Core's instructions -->")[1].replace(
        "- [ ] Dependency upgrade", "- [x] Dependency upgrade"
    )


@pytest.mark.parametrize(
    ("anchor", "replacement"),
    [
        ("## Proposed change", "## Summary"),
        ("## Proposed change", "## Proposed change\n## Proposed change"),
        ("## Type of change", "## Category"),
        ("- [ ] Dependency upgrade", "- [ ] Dependency change"),
        ("- [ ] Dependency upgrade", "## Another section\n- [ ] Dependency upgrade"),
    ],
)
def test_template_drift_fails_before_writing(core: Path, tmp_path: Path, anchor: str, replacement: str) -> None:
    (core / ".github/PULL_REQUEST_TEMPLATE.md").write_text(TEMPLATE.replace(anchor, replacement), encoding="utf-8")
    output = tmp_path / "body.md"
    run = subprocess.run(
        [sys.executable, str(RENDER), "1.0", "1.1", str(output)], cwd=core, capture_output=True, text=True, check=False
    )
    assert run.returncode != 0
    assert "PULL_REQUEST_TEMPLATE.md" in run.stderr
    assert not output.exists()
