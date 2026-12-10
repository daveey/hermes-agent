"""Session export behavior contracts."""

from hermes_cli.session_export_html import generate_html_export
import re
from hermes_cli.session_export_html import _generate_messages_html


# Tests for the HTML session export renderer.
def test_single_session_untitled_coalesces_none_title_and_model():
    """An un-named session (title/model still ``None`` until async title
    generation completes) is the default state, so the single-session export
    must fall back to human-readable defaults for the browser-tab ``<title>``
    and the ``Model:`` meta line — matching the on-page ``<h1>`` — instead of
    leaking the literal string ``None``."""
    session = {"id": "abc", "title": None, "model": None, "messages": []}
    html = generate_html_export(session)

    assert "<title>None</title>" not in html
    assert "<strong>Model:</strong> None" not in html


def test_role_is_escaped_in_html_export():
    messages = [
        {
            "role": "<img src=x onerror=alert(document.domain)>",
            "content": "hello",
            "timestamp": 1700000000,
        }
    ]

    html = _generate_messages_html(messages)

    assert "<img src=x onerror=alert(document.domain)>" not in html
    assert "&lt;img src=x onerror=alert(document.domain)&gt;" in html
    # The class attribute must remain a single, well-formed token: a crafted
    # role must not break out of it nor split into several unintended classes.
    class_value = re.search(r'class="(message message-[^"]*active)"', html)
    assert class_value is not None
    assert " message-" in class_value.group(1)  # exactly one message-<role> class
    assert class_value.group(1).count("message-") == 1
