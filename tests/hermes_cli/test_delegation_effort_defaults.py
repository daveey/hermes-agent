"""Delegation picker labels its independent effort default."""


def test_picker_names_the_delegation_default(monkeypatch):
    from hermes_cli import main_provider_setup as setup
    labels = []
    monkeypatch.setattr(setup, "_prompt_reasoning_effort_selection", lambda *a, **kw: labels.append(kw["default_label"]))
    setup._prompt_aux_reasoning_effort("delegation", "")
    assert labels == ["Default (medium)"]