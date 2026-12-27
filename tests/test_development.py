import pytest
from django.core.management import call_command


@pytest.mark.django_db
def test_worker_token_can_print_only_the_token(capsys: pytest.CaptureFixture[str]) -> None:
    call_command("worker_token", "mac", verbosity=0)
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.startswith("swactory_worker_")
