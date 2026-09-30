from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = (
    ROOT / ".github" / "workflows" / "ci.yml",
    ROOT / ".github" / "workflows" / "critical-static.yml",
    ROOT / ".github" / "workflows" / "release-gate.yml",
    ROOT / ".github" / "workflows" / "user-scenario-matrix.yml",
    ROOT / ".github" / "workflows" / "dependency-lock.yml",
)

POLICY = "if: ${{ failure() || vars.CI_SUCCESS_ARTIFACTS_ENABLED == '1' }}"


def _upload_blocks(source: str) -> list[str]:
    lines = source.splitlines()
    blocks: list[str] = []
    for index, line in enumerate(lines):
        if "uses: actions/upload-artifact@" not in line:
            continue
        blocks.append("\n".join(lines[max(0, index - 5) : index + 12]))
    return blocks


def test_diagnostic_artifacts_are_failure_first() -> None:
    total = 0
    for workflow in WORKFLOWS:
        source = workflow.read_text(encoding="utf-8")
        blocks = _upload_blocks(source)
        assert blocks, workflow
        total += len(blocks)
        for block in blocks:
            assert POLICY in block, (workflow, block)
            assert "if: always()" not in block
            assert "continue-on-error: true" in block
    assert total >= 8


def test_success_artifacts_require_explicit_repository_opt_in() -> None:
    for workflow in WORKFLOWS:
        source = workflow.read_text(encoding="utf-8")
        assert "CI_SUCCESS_ARTIFACTS_ENABLED" in source


def test_artifact_retention_remains_short() -> None:
    for workflow in WORKFLOWS:
        source = workflow.read_text(encoding="utf-8")
        for block in _upload_blocks(source):
            assert "retention-days: 3" in block
