from __future__ import annotations

import json

from collective_board.cli import main


def test_init_missing_repository_returns_actionable_error(tmp_path, capsys):
    missing = tmp_path / "does-not-exist"

    result = main(["init", "--repo", str(missing)])

    assert result == 2
    error = json.loads(capsys.readouterr().err)
    assert error["error"]["code"] == "REPO_MISMATCH"
    assert error["error"]["message"] == (
        f"repository path does not exist or is inaccessible: {missing}"
    )
