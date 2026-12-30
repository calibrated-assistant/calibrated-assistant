"""The Docker image ships the hybrid (keyword + local vector) library search switched on (30 Dec 2026)."""
from pathlib import Path

from calibrated_assistant import semantic

ROOT = Path(__file__).resolve().parents[1]


def test_docker_image_installs_the_semantic_extra_and_turns_it_on():
    d = (ROOT / "Dockerfile").read_text()
    assert '".[semantic]"' in d and "OTHMAN_SEMANTIC=1" in d


def test_switch_reads_the_env_and_can_be_turned_off():
    assert semantic.enabled({"OTHMAN_SEMANTIC": "1"})
    assert not semantic.enabled({"OTHMAN_SEMANTIC": "0"})
    assert not semantic.enabled({})
