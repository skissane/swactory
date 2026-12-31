import pytest

from swactory.cli import main


@pytest.mark.django_db
def test_main_runs_a_management_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check"]) == 0
    assert "System check identified no issues" in capsys.readouterr().out
