import time
from pathlib import Path

from streamlit.testing.v1 import AppTest

from video_tool import studio as interface

APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


def widget(widgets, label):
    return next(item for item in widgets if item.label == label)


def test_streamlit_create_and_import_without_accounts(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_VIDEO_PROJECTS", str(tmp_path))
    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    assert not app.exception
    widget(app.text_input, "Project name").set_value("UI fixture")
    widget(app.text_area, "Video concept").set_value("Why multitasking causes traffic jams.")
    widget(app.button, "Create project").click()
    app.run()
    assert not app.exception
    widget(app.radio, "Workspace").set_value("Storyboard").run()
    assert not app.exception
    widget(app.text_area, "Or paste storyboard JSON").set_value(
        Path("examples/storyboard.json").read_text(encoding="utf-8")
    ).run()
    widget(app.button, "Import storyboard").click()
    app.run()
    assert not app.exception
    assert widget(app.metric, "Scenes").value == "3"
    widget(app.radio, "Workspace").set_value("Production").run()
    assert not app.exception
    assert widget(app.metric, "Character reference").value == "Pending"
    assert list(tmp_path.glob("*/project.json"))


def wait_for_ui(app, condition):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        app.run()
        assert not app.exception
        if condition(app):
            return
        time.sleep(0.12)
    raise AssertionError(
        f"The expected Streamlit state did not appear. "
        f"Metrics: {[(item.label, item.value) for item in app.metric]}. "
        f"Errors: {[item.value for item in app.error]}."
    )


def test_ui_requires_credit_approval_before_background_submission(studio, monkeypatch):
    store, project, provider = studio
    monkeypatch.setenv("AI_VIDEO_PROJECTS", str(store.root))
    monkeypatch.setattr(interface, "Higgsfield", lambda: provider)
    app = AppTest.from_file(APP_PATH, default_timeout=15).run()
    widget(app.radio, "Workspace").set_value("Production").run()
    widget(app.button, "Get credit estimate").click().run()
    wait_for_ui(
        app, lambda app: any(button.label == "Submit approved jobs" for button in app.button)
    )
    assert widget(app.button, "Submit approved jobs").disabled
    assert not provider.requests
    widget(
        app.checkbox, "Approve these jobs to spend credits in my Higgsfield workspace."
    ).check().run()
    widget(app.button, "Submit approved jobs").click().run()
    wait_for_ui(app, lambda app: widget(app.metric, "Character reference").value == "Ready")
    assert len(provider.requests) == 1
    assert store.load(project.id).jobs["reference"].job_id
