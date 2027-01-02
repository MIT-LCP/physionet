"""Tests for listing the projects published on PhysioNet."""

import pytest
import requests
import requests_mock as rm

import physionet
from physionet.api import PublishedProject

PUBLISHED_URL = "https://physionet.org/api/v1/projects/published/"
SEARCH_URL = "https://physionet.org/api/v1/projects/search/"


def project(slug, version, resource_type="Database", latest=True, date="2020-01-01"):
    return {
        "slug": slug,
        "version": version,
        "title": f"{slug} title",
        "short_description": "",
        "abstract": "",
        "core_doi": None,
        "version_doi": None,
        "is_latest_version": latest,
        "publish_date": date,
        "license": None,
        "dua": None,
        "main_storage_size": 0,
        "compressed_storage_size": 0,
        "resource_type": resource_type,
        "access_policy": "Open",
    }


PROJECTS = [
    project("mitdb", "1.0.0", date="2005-01-01"),
    project("ludb", "1.0.0", latest=False, date="2020-01-01"),
    project("ludb", "1.0.1", date="2021-01-01"),
    project("wfdb-python", "4.0", resource_type="Software"),
    project("challenge-2017", "1.0", resource_type="Challenge"),
]
TYPES = {"database", "software", "challenge", "model"}


def search(request, context):
    """Answer like PhysioNet: latest versions, filtered by type on the server."""
    wanted = [t.casefold() for t in request.qs.get("resource_type", ["all"])]
    if any(t != "all" and t not in TYPES for t in wanted):
        context.status_code = 400
        return {"error": "Invalid resource_type"}
    return [
        p
        for p in PROJECTS
        if p["is_latest_version"] and ("all" in wanted or p["resource_type"].casefold() in wanted)
    ]


def listed(**kwargs):
    with rm.Mocker() as mocker:
        mocker.get(SEARCH_URL, json=search)
        mocker.get(PUBLISHED_URL, json=PROJECTS)
        return physionet.list_projects(**kwargs), mocker.request_history


def test_lists_latest_version_of_every_project_by_slug():
    projects, history = listed()
    assert all(isinstance(p, PublishedProject) for p in projects)
    assert [(p.slug, p.version) for p in projects] == [
        ("challenge-2017", "1.0"),
        ("ludb", "1.0.1"),
        ("mitdb", "1.0.0"),
        ("wfdb-python", "4.0"),
    ]
    # The latest versions come from an empty search, without a resource type
    assert [r.url.split("?")[0] for r in history] == [SEARCH_URL]
    assert history[0].qs == {"search_term": [""]}


@pytest.mark.parametrize("resource_type", ["database", "Database", "DATABASE"])
def test_filters_by_resource_type_on_the_server(resource_type):
    projects, history = listed(resource_type=resource_type)
    assert [p.slug for p in projects] == ["ludb", "mitdb"]
    assert history[0].qs["resource_type"] == [resource_type.lower()]


@pytest.mark.parametrize("all_versions", [False, True])
def test_unknown_resource_type_is_an_error(all_versions):
    with pytest.raises(ValueError, match="no resource type 'dataset'"):
        listed(resource_type="dataset", all_versions=all_versions)


def test_all_versions_are_listed_in_publication_order():
    projects, history = listed(resource_type="Database", all_versions=True)
    assert [(p.slug, p.version) for p in projects] == [
        ("ludb", "1.0.0"),
        ("ludb", "1.0.1"),
        ("mitdb", "1.0.0"),
    ]
    assert [r.url for r in history] == [PUBLISHED_URL]


def test_all_versions_of_every_type():
    projects, _ = listed(all_versions=True)
    assert len(projects) == len(PROJECTS)


def test_resource_type_must_be_a_string():
    with pytest.raises(TypeError, match="resource_type"):
        physionet.list_projects(["database"])


def test_sends_credentials():
    with rm.Mocker() as mocker:
        mocker.get(SEARCH_URL, json=search)
        physionet.list_projects(username="user", password="pass")

    assert mocker.request_history[-1].headers["Authorization"].startswith("Basic ")


@pytest.mark.parametrize("all_versions", [False, True])
def test_offline(all_versions):
    with rm.Mocker() as mocker:
        mocker.get(SEARCH_URL, exc=requests.ConnectionError)
        mocker.get(PUBLISHED_URL, exc=requests.ConnectionError)
        with pytest.raises(ConnectionError, match="list its projects"):
            physionet.list_projects(all_versions=all_versions)
