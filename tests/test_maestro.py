from pathlib import Path

import pytest
import yaml

from journeys.drivers.maestro import parse_hierarchy

TREE = {"attributes": {}, "children": [
    {"attributes": {"class": "android.widget.FrameLayout"}, "children": [
        {"attributes": {"text": "Sign in", "class": "android.widget.TextView"}},
        {"attributes": {"resource-id": "com.example:id/email", "class": "android.widget.EditText",
                        "hintText": "Email", "focused": "true"}},
        {"attributes": {"text": "Next", "resource-id": "com.example:id/next",
                        "class": "android.widget.Button", "enabled": "false", "clickable": "true"}},
        {"attributes": {"accessibilityText": "Close", "class": "android.widget.ImageView", "clickable": "true"}},
        {"attributes": {"class": "android.view.View", "clickable": "true"}},
        {"attributes": {"text": "Dark", "class": "android.widget.Switch", "checked": "true"}},
    ]}]}


def test_parse_hierarchy():
    s = parse_hierarchy(TREE)
    got = [(e.kind, e.text, e.id, e.state) for e in s.elements]
    assert got == [
        ("Text", "Sign in", "", ()),
        ("Field", "Email", "com.example:id/email", ("focused",)),
        ("Button", "Next", "com.example:id/next", ("disabled",)),
        ("Image", "Close", "", ()),
        ("Button", "", "", ()),
        ("Switch", "Dark", "", ("checked",)),
    ]
    assert [e.ref for e in s.elements] == ["@1", "@2", "@3", "@4", "@5", "@6"]


# Maestro runs ${...} as JavaScript when a } comes before the next $ (Env.evaluateScripts); \\${...} it keeps
MAESTRO_KEEPS = {"${x}": "\\${x}", "\\${x}": "\\\\${x}", "a${b}$c}": "a\\${b}$c}", "${}": "\\${}",
                 "${x": "${x", "${a$}": "${a$}", "$5 {x}": "$5 {x}"}


@pytest.mark.parametrize("text", MAESTRO_KEEPS)
def test_the_driver_flow_keeps_each_dollar_brace_as_text(text):
    from journeys.drivers.maestro import flow_text
    from phone_sim import speedrun_reads
    y = flow_text("com.example.app", [{"inputText": text}])
    assert y.endswith(f"\n- inputText: {MAESTRO_KEEPS[text]}\n")
    assert speedrun_reads(yaml.safe_load(y.split("---\n", 1)[1]), log_line=False) == [{"inputText": text}]


def test_a_regex_with_an_escaped_dollar_count_reaches_maestro_as_written():
    """/a\\${2}/ (two $) is the only ${ a regex can hold (regex_parity); Maestro would drop its \\."""
    from journeys.actions import to_selector
    from journeys.drivers.maestro import flow_text
    from phone_sim import speedrun_reads
    y = flow_text("com.example.app", [{"tapOn": to_selector("/a\\${2}/")}])
    assert y.endswith("\n- tapOn: (?-ims)a\\\\${2}\n")
    assert speedrun_reads(yaml.safe_load(y.split("---\n", 1)[1]), log_line=False) == [{"tapOn": "(?-ims)a\\${2}"}]


def test_the_export_keeps_dollar_name_for_maestro():
    """A team runs the export with -e NAME=...: there ${NAME} must reach Maestro as written."""
    from journeys.formats.maestro import export
    from journeys.pack import Pack
    pack = Pack.load(Path(__file__).parent.parent / "examples" / "settings-pack")
    flow, notes = export(pack, pack.journeys["search-settings"])
    assert "\n- inputText: ${DEMO_SEARCH}\n" in flow and any("as JavaScript" in n for n in notes)


def test_the_sim_evaluates_no_log_line_for_maestro():
    """Maestro evaluates each field only (Env.evaluateScripts); Speedrun also evaluates "text", id: id."""
    from phone_sim import _RunsScript, speedrun_reads
    flow = [{"tapOn": {"text": "${a", "id": "}"}}]
    assert speedrun_reads(flow, log_line=False) == flow
    with pytest.raises(_RunsScript):
        speedrun_reads(flow)


def test_the_export_keeps_an_escaped_dollar_brace_as_written(pack_dir):
    """Maestro drops the \\ of \\${...}: the export doubles it, so /a\\${2}/ still matches "a$$"."""
    from journeys.formats.maestro import export
    from journeys.pack import Pack
    from phone_sim import speedrun_reads
    (pack_dir / "journeys" / "esc.yaml").write_text('- name: esc\n  steps:\n    - expect: SETTINGS-HOME\n'
                                                    '    - do: [{tap: "/a\\\\${2}/"}]\n    - input: "\\\\${a b}"\n'
                                                    '    - input: "\\\\${x"\n    - input: "a\\\\${b$c}"\n')
    pack = Pack.load(pack_dir)
    flow, notes = export(pack, pack.journeys["esc"])
    assert "\n- tapOn: (?-ims)a\\\\${2}\n" in flow and "\n- inputText: \\\\${a b}\n" in flow
    assert not any("as JavaScript" in n for n in notes)
    sent = speedrun_reads(yaml.safe_load(flow.split("---\n", 1)[1]), log_line=False)
    assert sent[-4:] == [{"tapOn": "(?-ims)a\\${2}"}, {"inputText": "\\${a b}"}, {"inputText": "\\${x"},
                         {"inputText": "a\\${b$c}"}]


def test_the_export_notes_what_maestro_reads_another_way(pack_dir):
    from journeys.formats.maestro import export
    from journeys.pack import Pack
    (pack_dir / "journeys" / "notes.yaml").write_text('- name: notes\n  steps:\n    - expect: SETTINGS-HOME\n'
                                                      '    - input: "C:\\\\${DEMO_SEARCH}"\n')
    pack = Pack.load(pack_dir)
    notes = export(pack, pack.journeys["notes"])[1]
    assert any("right before ${NAME}" in n for n in notes) and not any("account field" in n for n in notes)
    y = pack_dir / "pack.yaml"
    y.write_text(y.read_text() + "accounts:\n  demo: {user: DEMO_USER}\n")
    (pack_dir / "journeys" / "notes.yaml").write_text('- name: notes\n  steps:\n    - expect: SETTINGS-HOME\n'
                                                      '    - input: "${demo.user}"\n')
    pack = Pack.load(pack_dir)
    assert not pack.errors
    notes = export(pack, pack.journeys["notes"])[1]
    assert any("account field" in n for n in notes) and not any("right before ${NAME}" in n for n in notes)
