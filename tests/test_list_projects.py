"""Tests for listing the projects published on PhysioNet."""

import pytest
import requests
import requests_mock as rm

import physionet
from physionet.api import PublishedProject

PUBLISHED_URL = "https://physionet.org/api/v1/projects/published/"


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


def listed(**kwargs):
    with rm.Mocker() as mocker:
        mocker.get(PUBLISHED_URL, json=PROJECTS)
        return physionet.list_projects(**kwargs)


def test_lists_latest_version_of_every_project_by_slug():
    projects = listed()
    assert all(isinstance(p, PublishedProject) for p in projects)
    assert [(p.slug, p.version) for p in projects] == [
        ("challenge-2017", "1.0"),
        ("ludb", "1.0.1"),
        ("mitdb", "1.0.0"),
        ("wfdb-python", "4.0"),
    ]


@pytest.mark.parametrize("resource_type", ["database", "Database", "DATABASE"])
def test_filters_by_resource_type_in_any_case(resource_type):
    projects = listed(resource_type=resource_type)
    assert [p.slug for p in projects] == ["ludb", "mitdb"]
    assert {p.resource_type for p in projects} == {"Database"}


def test_unknown_resource_type_lists_nothing():
    assert listed(resource_type="dataset") == []


def test_all_versions_are_listed_in_publication_order():
    projects = listed(resource_type="database", all_versions=True)
    assert [(p.slug, p.version) for p in projects] == [
        ("ludb", "1.0.0"),
        ("ludb", "1.0.1"),
        ("mitdb", "1.0.0"),
    ]


def test_resource_type_must_be_a_string():
    with pytest.raises(TypeError, match="resource_type"):
        physionet.list_projects(["database"])


def test_sends_credentials():
    with rm.Mocker() as mocker:
        mocker.get(PUBLISHED_URL, json=PROJECTS)
        physionet.list_projects(username="user", password="pass")

    assert mocker.request_history[-1].headers["Authorization"].startswith("Basic ")


def test_offline():
    with rm.Mocker() as mocker:
        mocker.get(PUBLISHED_URL, exc=requests.ConnectionError)
        with pytest.raises(ConnectionError, match="list its projects"):
            physionet.list_projects()
