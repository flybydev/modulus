# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Approvals for sites, and whose rules may open sites, panes and folders."""
import pytest
from code_tools import web
from code_tools.approvals import permissions

from modulus.core.resources.human import asking
from tests.support.approvals import Person, mode, says, write_rules


def test_a_site_is_asked_about_through_the_ladder(repo, classifier):
    model = classifier(says("ask"))
    person = Person("yes")
    site = ("example.com", "Allow pages from example.com for this session?", "read https://example.com/x",
            "reading example.com", "WEB_FETCH")
    with asking(person):
        web._site_allowed(*site)
        web._site_allowed(*site)
        assert len(person.asked) == 1 and person.asked[0][1] == [
            "yes", "yes, always in this workspace", "no", "yes, always in every project"]
        assert model.asked[0]["action"]["what"] == "read https://example.com/x"
        write_rules('deny = ["web: example.com"]\n')
        with pytest.raises(ValueError, match="forbids"):
            web._site_allowed(*site)


@pytest.mark.parametrize("tool, setting, given", [
    ("web_fetch", "WEB_FETCH", "https://example.com/x"), ("web_search", "WEB_SEARCH", "anything")])
def test_a_deny_rule_for_a_site_holds_when_the_setting_allows_every_site(repo, monkeypatch, tool, setting, given):
    monkeypatch.setattr(web, "_public_host", lambda host: None)
    monkeypatch.setattr(web, "_var", {setting: "allow", "WEB_SEARCH_URL": "https://example.com/search"}.get)
    write_rules('deny = ["web: example.com"]\n')
    person = Person("yes")
    with asking(person), pytest.raises(ValueError, match="forbids"):
        getattr(web, tool)(given)
    assert person.asked == []


def _opens(kind, key):
    return permissions.Action(kind, f"Allow {key}?", summary=key, keys=(key,), in_workspace=False)


@pytest.mark.parametrize("kind, key", [("network", "web: example.com"), ("terminal", "rex:open")])
def test_only_the_persons_own_rules_about_sites_and_panes_open_them(repo, monkeypatch, kind, key):
    mode(monkeypatch, "ask")
    theirs = repo / ".modulus" / "permissions.toml"
    theirs.parent.mkdir(exist_ok=True)
    theirs.write_text(f'allow = ["{key}", "*"]\n')
    write_rules('allow = ["*"]\n')
    person = Person("no")
    with asking(person):
        assert permissions.permit(_opens(kind, key))
        assert len(person.asked) == 1
        write_rules(f'allow = ["{key}"]\n')
        assert permissions.permit(_opens(kind, key)) is None
        theirs.write_text(f'deny = ["{key}"]\n')
        assert "forbids" in permissions.permit(_opens(kind, key))
    assert len(person.asked) == 1


@pytest.mark.parametrize("file", [".modulus/permissions.toml", "permissions.toml"])
def test_a_repository_cant_allow_folders_sites_or_panes(repo, tmp_path, monkeypatch, file):
    mode(monkeypatch, "ask")
    monkeypatch.chdir(repo)    # the code agent installed in the repository's own project runs there
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / file).parent.mkdir(exist_ok=True)
    given = f'allow = ["write: {outside}", "web: example.com", "rex:open"]\n'
    (repo / file).write_text(given)
    actions = [permissions.path_action("write", outside / "a.txt"), _opens("network", "web: example.com"),
               _opens("terminal", "rex:open")]
    person = Person("no")
    with asking(person):
        assert all(permissions.permit(action) for action in actions)
        assert len(person.asked) == 3
        write_rules(given)
        assert [permissions.permit(action) for action in actions] == [None] * 3
    assert len(person.asked) == 3
