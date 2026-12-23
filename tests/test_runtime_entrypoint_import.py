from pathlib import Path
import subprocess

import pytest

from scripts.check_runtime_imports import check_runtime_imports


ROOT = Path(__file__).resolve().parents[1]


def test_import_uses_real_entrypoint_and_isolated_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN", "not-a-live-value")
    (tmp_path / "main.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "assert 'GROWTH_YANDEX_TOKEN' not in os.environ\n"
        "assert os.environ['APP_ENV'] == 'test'\n"
        "assert os.environ['PAYMENT_HTTP_ENABLED'] == '0'\n"
        "assert Path.cwd() != Path(__file__).parent\n"
        "def create_application():\n"
        "    raise AssertionError('must never start')\n"
    )
    check_runtime_imports(tmp_path)


@pytest.mark.parametrize("source", [
    "import never_installed_metro_fixture\n",
    "import socket\nsocket.getaddrinfo('localhost', 80)\n",
    "create_application = None\n",
])
def test_bad_entrypoint_fails_before_deploy(tmp_path, source):
    (tmp_path / "main.py").write_text(source)
    with pytest.raises(subprocess.CalledProcessError):
        check_runtime_imports(tmp_path)


def test_production_only_gate_precedes_dev_dependencies_and_immutable_sealing():
    workflow = (ROOT / ".github/workflows/release-gate.yml").read_text()
    assert workflow.index("-r requirements.txt") < workflow.index(
        "python scripts/check_runtime_imports.py") < workflow.index("-r requirements-dev.txt")
    builder = (ROOT / "scripts/build_immutable_release.sh").read_text()
    assert builder.index('--no-compile --require-hashes') < builder.index(
        'check_archived_runtime_imports "$BUILD_DIR"') < builder.index('tree-digest "$BUILD_DIR"')
    assert 'check_archived_runtime_imports "$FINAL_DIR"' in builder
    compatibility = (ROOT / "scripts/check_release_runtime_compatibility.sh").read_text()
    assert compatibility.index("import main") < compatibility.index("init_db()")
