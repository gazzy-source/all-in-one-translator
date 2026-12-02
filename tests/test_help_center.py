"""Exercise every reachable Help screen using the same keyboard data Telegram sends back."""

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests.test_e2e_group import make_settings
from translator_bot import billing, help_center
from translator_bot.app import _host_busy
from translator_bot.storage import User


@pytest.mark.parametrize(("group", "private", "owner", "enabled"), [
    (False, False, False, False), (False, True, False, True),
    (True, False, False, True), (True, True, True, True),
])
def test_help_tree(tmp_path: Path, group: bool, private: bool, owner: bool, enabled: bool) -> None:
    settings = make_settings(tmp_path, MEDIA_ENABLED=enabled)
    reader = help_center.Reader(User(10, paused=group), group, private, owner, private, "translator<&")
    plan = billing.Plan(enabled=enabled)
    pending = ["home"]
    seen = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        assert help_center.valid_path(path)
        text, kb = help_center.render(path, reader, settings, plan)
        assert len(text.encode("utf-16-le")) // 2 < 4096
        ET.fromstring("<message>" + text + "</message>")  # generated HTML must be balanced and escaped
        data = [b.callback_data or "" for row in kb.inline_keyboard for b in row]
        assert all(0 < len(d.encode()) <= 64 for d in data)
        if path != "home":
            assert data[-2:] == ["help:" + (path.rpartition("/")[0] or "home"), "help:home"]
        pending.extend(d.removeprefix("help:") for d in data if d.startswith("help:"))
        if not group:
            assert not any(d.startswith(("me:groups", "me:stop", "me:resume")) for d in data)
        if not private and not group:
            assert all(d.startswith("help:") for d in data)
    assert ("admin" in seen) == owner
    assert ("plans" in seen) == (enabled and private)
    assert {"group", "group/write", "issues/missing", "issues/delay", "issues/wrong", "setup", "privacy",
            "commands"} <= seen
    # nobody is walked through private-chat pages they can't use (they would only say "not available")
    assert ("private" in seen) == private and ("private/media" in seen) == (private and enabled)
    assert ("group/write/inline" in seen) == private  # this reader has inline access exactly when private


@pytest.mark.parametrize(("free", "life", "buy"), [(True, False, False), (False, True, False), (False, False, True)])
def test_plan_entitlements(tmp_path: Path, free: bool, life: bool, buy: bool) -> None:
    reader = help_center.Reader(User(1, private_used=2, private_credit=3, free_pass=free, lifetime=life),
                                False, True, False, False, "bot")
    text, kb = help_center.render("plans", reader, make_settings(tmp_path),
                                  billing.Plan(free=7, pack_size=9, pack_price=11))
    assert ("pay:pack" in str(kb)) == buy
    if buy:
        assert "<b>8</b>" in text and "11 ⭐" in text
    else:
        assert "unlimited" in text


def test_old_help_buttons_still_open_the_closest_page(tmp_path: Path) -> None:
    reader = help_center.Reader(User(10), True, False, False, False, "bot")
    s, plan = make_settings(tmp_path), billing.Plan(enabled=False)
    for old, new in (("start", "home"), ("more", "home"), ("members", "group"), ("read", "group")):
        assert help_center.valid_path(old)
        assert help_center.render(old, reader, s, plan)[0] == help_center.render(new, reader, s, plan)[0]
    for old, new in (("start/private", "private"), ("more/privacy", "privacy"), ("start/group/members", "group"),
                     ("issues/missing", "issues/missing")):
        assert help_center.render(old, reader, s, plan)[0] == help_center.render(new, reader, s, plan)[0]


def test_group_reader_home_shows_status_and_actions_first(tmp_path: Path) -> None:
    reader = help_center.Reader(User(10, paused=True), True, False, False, False, "bot")
    text, kb = help_center.render("home", reader, make_settings(tmp_path), billing.Plan(enabled=False))
    data = [b.callback_data or "" for row in kb.inline_keyboard for b in row]
    assert "(automatic)" in text and "paused" in text
    assert data[:3] == ["me:resume~home", "lang:menu~home", "recent:menu:0~home"]
    assert "help:private" not in data  # group-only reader: no private-chat pages


def test_linux_pressure(tmp_path: Path) -> None:
    assert not _host_busy(tmp_path)
    (tmp_path / "cpu").write_text("some avg10=1 avg60=2 avg300=1 total=100")
    (tmp_path / "memory").write_text("some avg60=99\nfull avg60=11")
    assert _host_busy(tmp_path)
    (tmp_path / "memory").write_text("full avg60=1")
    assert not _host_busy(tmp_path)


def test_large_recipient_lists_have_bounded_pages() -> None:
    from translator_bot import ui

    users = [User(i) for i in range(1, 151)]
    first = ui.recipients_kb(users)
    last = ui.recipients_kb(users, 10**10)
    assert len(first.inline_keyboard) == ui.PAGE + 1
    assert first.inline_keyboard[-1][0].callback_data == "own:recipients:1"
    assert last.inline_keyboard[-2][0].callback_data == "own:revoke:150"
    assert last.inline_keyboard[-1][0].callback_data == "own:recipients:7"


def test_help_and_settings_promise_only_what_the_reader_can_do(tmp_path: Path) -> None:
    from translator_bot import ui
    from translator_bot.storage import Chat

    s = make_settings(tmp_path)
    private_only = help_center.Reader(User(10), False, True, False, True, "bot")
    _text, kb = help_center.render("prefs", private_only, s, billing.Plan(enabled=False))
    data = [b.callback_data or "" for row in kb.inline_keyboard for b in row]
    assert not any(d.startswith("me:orig") for d in data)  # private replies never quote the original
    group_only = help_center.Reader(User(11), True, False, False, False, "bot")
    text, _kb = help_center.render("write", group_only, s, billing.Plan(enabled=False))
    assert "Send opens the inline picker" not in text and "use Copy" in text
    text, _kb = help_center.render("commands", help_center.Reader(User(12), False, False, False, False, "bot"), s,
                                   billing.Plan(enabled=False))
    assert "/groups" not in text
    assert "Automatic" in str(ui.settings_kb(User(13), "en"))
    labels = str(ui.chat_settings_kb(Chat(-1, settings={}), 120))
    assert "≤2 min" in labels and "≤1 min" not in labels
    assert "≤90 s" in str(ui.chat_settings_kb(Chat(-1, settings={}), 90))
    assert "A&B" in str(ui.recipients_kb([User(14, first_name="A&B")])) and "&amp;" not in str(
        ui.recipients_kb([User(14, first_name="A&B")]))
    assert "free here" in ui.terms_text(billing.Plan(enabled=False))
    privacy = ui.privacy_text(30, 48)
    assert "video frames and voice audio may be sent to Google Gemini" in privacy and "30 days" in privacy
