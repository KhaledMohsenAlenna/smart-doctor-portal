"""Phase 2 UX pass: Arabic auth pages (RTL), logical CSS properties, WCAG AA contrast of text colours,
role navigation, and no inline JavaScript in the new screens."""
import re
from pathlib import Path

import pytest

from backend.models import Role, SupportStaff
from conftest import _save, _user

ROOT = Path(__file__).resolve().parents[2]
CSS = (ROOT / "src" / "frontend" / "css" / "style.css").read_text(encoding="utf-8")
NEW_VIEWS = ("reception_console.html", "reception_book.html", "family.html", "insurance_admin.html",
             "login.html", "register.html")


def _contrast(foreground, background):
    def luminance(color):
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        channels = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]
    high, low = sorted((luminance(foreground), luminance(background)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _var(name):
    return re.search(rf"--{name}:\s*(#[0-9a-fA-F]{{6}})", CSS).group(1)


@pytest.mark.parametrize("path", ["/login", "/register", "/forgot-password"])
def test_auth_pages_are_translated_and_right_to_left(app, path):
    client = app.test_client()
    client.get("/lang/ar")
    body = client.get(path).get_data(as_text=True)
    assert 'dir="rtl"' in body and 'lang="ar"' in body
    assert "كلمة المرور" in body or "البريد" in body
    assert "ClinicCare2026" not in body and "demo" not in body.lower()


def test_stylesheet_uses_logical_properties_only():
    physical = re.findall(r"(?:margin|padding|border)-(?:left|right)\b|text-align:\s*(?:left|right)|"
                          r"(?<![-\w])(?:left|right)\s*:", CSS)
    assert physical == []


@pytest.mark.parametrize("text, background", [("text", "bg"), ("muted", "bg"), ("muted", "surface"),
                                              ("warning", "warning-bg"), ("danger", "danger-bg"),
                                              ("success", "success-bg"), ("primary", "surface")])
def test_text_colours_meet_wcag_aa(text, background):
    assert _contrast(_var(text), _var(background)) >= 4.5


@pytest.mark.parametrize("name", NEW_VIEWS)
def test_new_views_have_no_inline_javascript(name):
    source = (ROOT / "src" / "frontend" / "views" / name).read_text(encoding="utf-8")
    assert "<script" not in source and not re.search(r"\son[a-z]+\s*=", source)


def test_reception_navigation(app, database, data, login):
    with app.app_context(), database.transaction():
        user = _user(database, "front@test.local", Role.SUPPORT)
        _save(database, SupportStaff(user_id=user.user_id, clinic_id=data["clinic_a"], full_name="Front Desk"))
    body = login((user.user_id, Role.SUPPORT, data["clinic_a"])).get("/reception").get_data(as_text=True)
    assert 'href="/reception/book"' in body and 'href="/support/contact"' in body
    assert 'href="/admin/ops"' not in body
