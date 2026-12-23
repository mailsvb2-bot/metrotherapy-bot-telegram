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


def _step_blocks(source: str) -> list[str]:
    """Return complete top-level GitHub Actions step blocks.

    A fixed line window around an action is unsafe: a neighbouring step can
    contain its own `if:` expression and produce false positives. Step
    boundaries are part of the workflow structure, so tests must respect them.
    """
    lines = source.splitlines()
    starts = [
        index
        for index, line in enumerate(lines)
        if line.startswith("      - ") and not line.startswith("        ")
    ]
    blocks: list[str] = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        blocks.append("\n".join(lines[start:end]))
    return blocks


def _upload_blocks(source: str) -> list[str]:
    return [
        block
        for block in _step_blocks(source)
        if "uses: actions/upload-artifact@" in block
    ]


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


def test_empty_deploy_audit_pushes_do_not_queue_linux_quality_but_every_material_change_does():
    import yaml

    for name in ("ci.yml", "critical-static.yml", "release-gate.yml", "user-scenario-matrix.yml"):
        workflow = yaml.load((ROOT / ".github" / "workflows" / name).read_text(), Loader=yaml.BaseLoader)
        triggers = workflow["on"]
        assert triggers["push"]["paths"] == ["**"], name
        assert "pull_request" in triggers and "workflow_dispatch" in triggers, name
        assert triggers["push"].get("branches", ["main"]) == ["main"], name
        assert "github.sha" in workflow["concurrency"]["group"], name
