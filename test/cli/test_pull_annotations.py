"""
`datatorch pull --annotations`: every format the command offers has a file
name to be saved under, and the name typed in any case reaches the server
spelled the way the server spells it.
"""

import pytest
from click.testing import CliRunner

from datatorch.api.pull import ANNOTATION_FILENAMES
from datatorch.cli.main import pull as pull_cli


def _run(monkeypatch, *args):
    seen = {}

    def fake_pull_project(*_args, **kwargs):
        seen.update(kwargs)
        return {
            "downloaded": 0,
            "skipped": 0,
            "missing": 0,
            "failed": 0,
            "annotations": [],
        }

    monkeypatch.setattr(pull_cli, "pull_project", fake_pull_project)
    monkeypatch.setattr(pull_cli.user_settings, "api_key", "test-key")
    result = CliRunner().invoke(pull_cli.pull, ["owner/project", *args])
    return result, seen


@pytest.mark.parametrize(
    "typed, sent",
    [
        ("coco", "COCO"),
        ("datatorch", "DataTorch"),
        ("yolo", "YOLO"),
        ("yolosegmentation", "YOLOSegmentation"),
        ("YOLOSegmentation", "YOLOSegmentation"),
    ],
)
def test_format_reaches_the_server_in_its_own_spelling(monkeypatch, typed, sent):
    result, seen = _run(monkeypatch, "--annotations", typed)
    assert result.exit_code == 0, result.output
    assert seen["annotations"] == sent
    assert sent in ANNOTATION_FILENAMES


def test_segmentation_is_saved_beside_the_box_labels_not_over_them():
    assert ANNOTATION_FILENAMES["YOLOSegmentation"] != ANNOTATION_FILENAMES["YOLO"]
    assert ANNOTATION_FILENAMES["YOLOSegmentation"].endswith(".zip")


def test_an_unknown_format_is_refused_before_anything_is_pulled(monkeypatch):
    result, seen = _run(monkeypatch, "--annotations", "voc")
    assert result.exit_code != 0
    assert seen == {}
