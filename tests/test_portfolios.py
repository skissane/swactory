import pytest
from django.test import Client

from swactory.core import jobs
from swactory.core.models import Portfolio


def names(portfolio: Portfolio) -> list[str]:
    return list(portfolio.repositories.values_list("name", flat=True))


def test_adding_and_changing_a_portfolio(admin_client: Client) -> None:
    assert "There are no portfolios yet" in admin_client.get("/portfolios/").content.decode()
    assert "Add a portfolio" in admin_client.get("/jobs/new/").content.decode()
    assert "New portfolio" in admin_client.get("/portfolios/new/").content.decode()
    text = "Owner/Repo\r\n\r\n https://github.com/another-org/tool.git \r\nhttps://github.com/owner/repo/\r\na/.github"
    response = admin_client.post("/portfolios/new/", {"name": "Shop", "add": text})
    assert response["Location"] == "/portfolios/"
    portfolio = Portfolio.objects.get()
    assert names(portfolio) == ["a/.github", "another-org/tool", "owner/repo"]
    assert "Add a portfolio" not in admin_client.get("/jobs/new/").content.decode()
    portfolios_page = admin_client.get("/portfolios/").content.decode()
    assert 'href="https://github.com/another-org/tool"' in portfolios_page
    assert f'href="/portfolios/{portfolio.pk}/"' in portfolios_page
    assert f'href="/portfolios/{portfolio.pk}/edit/"' in portfolios_page

    path = f"/portfolios/{portfolio.pk}/edit/"
    assert "Repositories to remove" in admin_client.get(path).content.decode()
    kept = portfolio.repositories.get(name="owner/repo")
    removed = [portfolio.repositories.get(name=name).pk for name in ("a/.github", "another-org/tool")]
    admin_client.post(path, {"name": "Shops", "remove": removed, "add": "owner/repo\nowner/new"})
    portfolio.refresh_from_db()
    assert portfolio.name == "Shops"
    assert names(portfolio) == ["owner/new", "owner/repo"]
    assert portfolio.repositories.get(name="owner/repo") == kept
    # Changing only the name leaves the repositories alone.
    admin_client.post(path, {"name": "Shop"})
    assert names(portfolio) == ["owner/new", "owner/repo"]


@pytest.mark.usefixtures("portfolio")
def test_another_portfolios_repository_cant_be_removed(admin_client: Client) -> None:
    mine = Portfolio.objects.get()
    other = Portfolio.objects.create(name="Other")
    other.repositories.create(name="owner/other")
    response = admin_client.post(
        f"/portfolios/{other.pk}/edit/", {"name": "Other", "remove": [mine.repositories.get().pk]}
    )
    assert "is not one of the available choices" in response.content.decode()
    assert names(mine) == ["owner/repo"]


@pytest.mark.parametrize("line", ["owner", "owner/..", "owner/.", "https://example.com/a/b", "a/b/c", f"a/{'b' * 200}"])
def test_a_bad_repository(admin_client: Client, line: str) -> None:
    response = admin_client.post("/portfolios/new/", {"name": "Shop", "add": f"owner/repo\n{line}"})
    assert response.status_code == 200
    assert f"{line} isn&#x27;t a GitHub repository" in response.content.decode()
    assert not Portfolio.objects.exists()


@pytest.mark.usefixtures("portfolio")
def test_a_repository_can_be_in_two_portfolios(admin_client: Client) -> None:
    admin_client.post("/portfolios/new/", {"name": "Shop", "add": "owner/repo"})
    assert Portfolio.objects.filter(repositories__name="owner/repo").count() == 2


@pytest.mark.usefixtures("portfolio")
def test_deleting_a_portfolio(admin_client: Client) -> None:
    url = "https://github.com/owner/repo/issues/7"
    job = jobs.submit(command="plan-issue", url=url, harness="agy", requested_by=None)
    path = f"/portfolios/{Portfolio.objects.get().pk}/delete/"
    assert admin_client.get(path).status_code == 405
    assert admin_client.post(path)["Location"] == "/portfolios/"
    assert not Portfolio.objects.exists()
    assert "owner/repo is no longer in a portfolio" in admin_client.get(f"/jobs/{job.pk}/").content.decode()


@pytest.mark.usefixtures("portfolio", "user")
def test_only_staff_can_change_portfolios(client: Client) -> None:
    client.login(username="simon", password="a password only for the tests")
    page = client.get("/portfolios/").content.decode()
    assert "owner/repo" in page
    assert "New portfolio" not in page
    portfolio = Portfolio.objects.get()
    assert client.get("/portfolios/new/").status_code == 403
    assert client.post(f"/portfolios/{portfolio.pk}/edit/", {"name": "x", "add": "a/b"}).status_code == 403
    assert client.post(f"/portfolios/{portfolio.pk}/delete/").status_code == 403
    assert names(portfolio) == ["owner/repo"]


def test_the_admin(admin_client: Client) -> None:
    def add(*repositories: str) -> str:
        fields = {f"repositories-{i}-name": name for i, name in enumerate(repositories)}
        counts = {"repositories-TOTAL_FORMS": str(len(repositories)), "repositories-INITIAL_FORMS": "0"}
        response = admin_client.post("/admin/core/portfolio/add/", {"name": "Shop", **counts, **fields}, follow=True)
        return response.content.decode()

    assert "/admin/core/portfolio/" in admin_client.get("/admin/").content.decode()
    assert "nonsense isn&#x27;t a GitHub repository" in add("nonsense")
    assert "Please correct the duplicate" in add("owner/repo", "Owner/Repo")
    assert not Portfolio.objects.exists()
    # The list of portfolios.
    assert "another-org/tool, owner/repo" in add("Owner/Repo", "https://github.com/another-org/tool")
    assert names(Portfolio.objects.get()) == ["another-org/tool", "owner/repo"]


@pytest.mark.usefixtures("portfolio")
def test_the_admin_adds_and_deletes_repositories_but_doesnt_change_them(admin_client: Client) -> None:
    portfolio = Portfolio.objects.get()
    current = portfolio.repositories.get()
    path = f"/admin/core/portfolio/{portfolio.pk}/change/"
    page = admin_client.get(path).content.decode()
    assert 'name="repositories-0-name"' not in page
    assert 'name="repositories-0-DELETE"' in page
    fields = {
        "name": "Mine",
        "repositories-TOTAL_FORMS": "2",
        "repositories-INITIAL_FORMS": "1",
        "repositories-0-id": str(current.pk),
        "repositories-0-portfolio": str(portfolio.pk),
        "repositories-0-name": "owner/changed",
        "repositories-1-portfolio": str(portfolio.pk),
        "repositories-1-name": "owner/new",
    }
    assert admin_client.post(path, fields).status_code == 302
    assert names(portfolio) == ["owner/new", "owner/repo"]
    fields |= {"repositories-TOTAL_FORMS": "1", "repositories-0-DELETE": "on"}
    assert admin_client.post(path, fields).status_code == 302
    assert names(portfolio) == ["owner/new"]
