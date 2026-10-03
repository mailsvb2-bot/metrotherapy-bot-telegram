from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / 'scripts' / 'assert_canonical_production_server.sh'


def test_canonical_server_guard_pins_exact_ipv4() -> None:
    source = GUARD.read_text(encoding='utf-8')
    assert 'EXPECTED_IPV4="147.45.146.112"' in source
    assert 'CANONICAL_SERVER_CHECK_OK project=Metrotherapy' in source
    assert 'allowed only on IPv4=' in source
    assert 'METRO_ALLOW' not in source


def test_all_server_deploy_entrypoints_require_canonical_guard() -> None:
    for relative in (
        'deploy.sh',
        'scripts/immutable_deploy.sh',
        'deploy/install_server.sh',
    ):
        source = (ROOT / relative).read_text(encoding='utf-8')
        assert 'assert_canonical_production_server.sh' in source, relative
