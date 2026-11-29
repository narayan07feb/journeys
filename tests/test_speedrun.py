from pathlib import Path

import pytest
import yaml

from journeys.actions import dump
from journeys.drivers import speedrun
from journeys.drivers.base import DriverError
from journeys.drivers.speedrun import SpeedrunDriver, flow, parse_look
from phone_sim import speedrun_reads, speedrun_refuses

LOOK = '''android 1080x2400, 9 elements
@1 Text "Sign in"
@2 Text "Say \\"hi\\"\\nnow"
@5 Field #phone-input hint="(555) 010-1234"
@6 View "checkbox, unchecked" #remember-me
@7 Button "Next" #next disabled
@8 Button "Continue as guest" #guest
@9 Switch "Dark theme" checked
@10 Field "a@b.co" #email focused error="Bad \\"email\\""
@11 Text "A very long label…"
Keyboard
'''


def test_parse_look():
    s = parse_look(LOOK)
    assert s.header == "android 1080x2400, 9 elements"
    by = {e.ref: e for e in s.elements}
    assert len(s.elements) == 9
    assert by["@1"].kind == "Text" and by["@1"].text == "Sign in"
    assert by["@2"].text == 'Say "hi"\nnow'
    assert by["@5"].text == "" and by["@5"].id == "phone-input" and by["@5"].state == ()
    assert by["@7"].id == "next" and by["@7"].state == ("disabled",)
    assert by["@9"].state == ("checked",)
    assert by["@10"].text == "a@b.co" and by["@10"].state == ("focused",)
    assert by["@11"].text.endswith("…")


def test_find_speedrun_prefers_env_then_third_party(tmp_path, monkeypatch):
    monkeypatch.setenv("JOURNEYS_SPEEDRUN", "/x/speedrun")
    assert speedrun.find_speedrun(tmp_path) is None  # a path that is not there is not a speedrun
    mine = tmp_path / "my-speedrun"
    mine.write_text("")
    mine.chmod(0o755)
    monkeypatch.setenv("JOURNEYS_SPEEDRUN", str(mine))
    assert speedrun.find_speedrun(tmp_path) == str(mine)
    monkeypatch.delenv("JOURNEYS_SPEEDRUN")
    for v in ("v0.4.2", "v0.4.9"):
        (tmp_path / "third_party" / "speedrun" / v).mkdir(parents=True)
        (tmp_path / "third_party" / "speedrun" / v / "speedrun").write_text("")
    assert speedrun.find_speedrun(tmp_path).endswith("v0.4.9/speedrun")


def test_skips_speedrun_in_home_dot_speedrun(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".speedrun").mkdir(parents=True)
    fake = home / ".speedrun" / "speedrun"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(home / ".speedrun"))
    monkeypatch.delenv("JOURNEYS_SPEEDRUN", raising=False)
    assert speedrun.find_speedrun(tmp_path / "empty") is None


def test_driver_runs_speedrun_with_private_home(tmp_path):
    """A stand-in speedrun binary records its HOME and args, and answers like the real one."""
    log = tmp_path / "calls.log"
    stub = tmp_path / "speedrun"
    stub.write_text(f'''#!/bin/sh
echo "HOME=$HOME ARGS=$*" >> {log}
case "$1" in
  look) printf 'android 10x10, 1 elements\\n@1 Text "Hi" #hi\\n';;
  do) cat >> {log}; if grep -q Nope {log}; then echo 'FAILED Tap on "Nope"  1.0 s'; echo '  Element not found'; exit 1; fi;;
esac
''')
    stub.chmod(0o755)
    d = SpeedrunDriver(str(stub), tmp_path / "srhome")
    d.start("com.example", "emulator-5554")
    assert d.look().elements[0].id == "hi"
    assert d.do([{"tapOn": "Hi"}, "back"]).ok
    res = d.do([{"tapOn": "Nope"}])
    assert not res.ok and "Element not found" in res.message
    d.stop()
    text = log.read_text()
    assert f"HOME={tmp_path / 'srhome'}" in text and str(Path.home()) + " " not in text
    assert "session start --app com.example --platform android --animations normal --device emulator-5554" in text
    assert "- tapOn: Hi\n- back\n" in text and "session stop" in text


def test_foreground_app_from_dumpsys(tmp_path, monkeypatch):
    import subprocess as sp
    d = SpeedrunDriver("/bin/true", tmp_path / "h")
    out = b"  mCurrentFocus=Window{1a2b3c u0 com.android.settings/com.android.settings.Settings}\n"
    monkeypatch.setattr(d, "_adb", lambda *a: sp.CompletedProcess(a, 0, out, b""))
    assert d.foreground_app() == "com.android.settings"
    monkeypatch.setattr(d, "_adb", lambda *a: sp.CompletedProcess(a, 0, b"nothing", b""))
    assert d.foreground_app() is None


def test_shared_device_guard_refuses_what_speedrun_would_change(tmp_path, monkeypatch):
    """On a real phone the pack does not allow to change, start stops before `session start`."""
    import subprocess as sp
    phone = {"getprop ro.kernel.qemu": b"", "getprop ro.build.version.sdk": b"36",
             "ls /data/local/tmp/speedrun-agent-*.apk 2>/dev/null": b"/data/local/tmp/speedrun-agent-ab12.apk\n",
             "pidof dev.mobile.maestro dev.mobile.maestro.test": b"4242"}
    adb = lambda *a: sp.CompletedProcess(a, 0, phone.get(" ".join(a[1:]), b""), b"")
    started = []
    d = SpeedrunDriver("/bin/true", tmp_path / "h")
    monkeypatch.setattr(d, "_adb", adb)
    monkeypatch.setattr(d, "_sr", lambda *a, **k: started.append(a) or sp.CompletedProcess(a, 0, "", ""))
    with pytest.raises(DriverError) as e:
        d.start("com.example", "192.168.0.5:5555")
    assert "SDK 36" in str(e.value) and "speedrun-agent-ab12.apk" in str(e.value) and "Maestro" in str(e.value)
    assert started == []
    phone.update({"getprop ro.build.version.sdk": b"30", "ls /data/local/tmp/speedrun-agent-*.apk 2>/dev/null": b"",
                  "pidof dev.mobile.maestro dev.mobile.maestro.test": b""})
    d.start("com.example", "192.168.0.5:5555")  # Android 11, nothing to change: allowed
    assert started
    started.clear()
    phone["getprop ro.build.version.sdk"] = b"36"
    d.allow_changes = ["192.168.0.5:5555"]  # a listed serial: no guard
    d.start("com.example", "192.168.0.5:5555")
    assert started


def test_shared_device_guard_refuses_any_animation_scale_write(tmp_path, monkeypatch):
    """Speedrun writes the scales at session start: only a no-op (normal on a device at 1) may run."""
    import subprocess as sp
    phone = {"getprop ro.build.version.sdk": b"30", "settings get global window_animation_scale": b"1.0",
             "settings get global transition_animation_scale": b"1.0",
             "settings get global animator_duration_scale": b"0.5"}
    adb = lambda *a: sp.CompletedProcess(a, 0, phone.get(" ".join(a[1:]), b""), b"")
    started = []
    for animations, scale, ok in (("normal", b"0.5", False), ("off", b"1", False), ("normal", b"1", True)):
        phone["settings get global animator_duration_scale"] = scale
        d = SpeedrunDriver("/bin/true", tmp_path / "h", animations=animations)
        monkeypatch.setattr(d, "_adb", adb)
        monkeypatch.setattr(d, "_sr", lambda *a, **k: started.append(a) or sp.CompletedProcess(a, 0, "", ""))
        if ok:
            d.start("com.example", "192.168.0.5:5555")
        else:
            with pytest.raises(DriverError, match="animation"):
                d.start("com.example", "192.168.0.5:5555")
    assert len(started) == 1


def test_a_stop_during_session_start_closes_the_session(tmp_path, monkeypatch):
    import subprocess as sp
    calls = []

    def sr(*a, **k):
        calls.append(a)
        if a[:2] == ("session", "start"):
            raise KeyboardInterrupt
        return sp.CompletedProcess(a, 0, "", "")
    d = SpeedrunDriver("/bin/true", tmp_path / "h")
    d.allow_changes = "any"
    monkeypatch.setattr(d, "_sr", sr)
    with pytest.raises(KeyboardInterrupt):
        d.start("com.example", "emulator-5554")
    assert calls[-1] == ("session", "stop")


def test_an_unreadable_device_is_not_a_safe_one(tmp_path, monkeypatch):
    import subprocess as sp
    started = []
    d = SpeedrunDriver("/bin/true", tmp_path / "h")
    monkeypatch.setattr(d, "_adb", lambda *a: sp.CompletedProcess(a, 1, b"", b"error: device offline"))
    monkeypatch.setattr(d, "_sr", lambda *a, **k: started.append(a) or sp.CompletedProcess(a, 0, "", ""))
    with pytest.raises(DriverError, match="cannot read the device"):
        d.start("com.example", "192.168.0.5:5555")
    assert started == []


# Each line read back unchanged by Speedrun v0.4.14's own YAML reader (host/yaml.odin, built and run on the Mac);
# it ends a quoted text at a line break and reads only the escapes 0 b t n f r e " \\ / space x u U, and
# `speedrun do` swaps any @<digit> outside quotes for a look ref before reading (host/session.odin resolve_refs).
SPEEDRUN_READS = {
    "a" + chr(0x85) + "b": 'text: "a\\x85b"',
    "a" + chr(7) + "b": 'text: "a\\x07b"',
    "a" + chr(0x0B) + "b": 'text: "a\\x0Bb"',
    "a" + chr(0x2028) + "b": 'text: "a\\u2028b"',
    "a" + chr(0x2029) + "b": 'text: "a\\u2029b"',
    "a\nb": 'text: "a\\nb"',
    "a\n\nb": 'text: "a\\n\\nb"',
    "ab\n": 'text: "ab\\n"',
    "a\tb": 'text: "a\\tb"',
    "a\r\nb": 'text: "a\\r\\nb"',
    "a" + chr(0xA0) + "b": 'text: "a\\xA0b"',
    "Caf" + chr(0xE9): 'text: "Caf\\xE9"',
    "a" + chr(0x1F600) + "b": 'text: "a\\U0001F600b"',
    "user@2x.png": 'text: "user\\x402x.png"',
    "it's @3": 'text: "it\'s \\x403"',
    'a"@2\n': 'text: "a\\"\\x402\\n"',
    "a@b": "text: a@b",
    "a\\Nb": "text: a\\Nb",
    "Settings": "text: Settings",
    "": "text: \'\'",
    " ".join(["word"] * 40): "text: " + " ".join(["word"] * 40),
}


@pytest.mark.parametrize("text", SPEEDRUN_READS)
def test_flow_writes_each_text_as_speedrun_reads_it(text):
    y = flow([{"tapOn": {"text": text}}])
    assert y == "- tapOn:\n    " + SPEEDRUN_READS[text] + "\n"
    assert yaml.safe_load(y) == [{"tapOn": {"text": text}}] and speedrun_refuses(y) == ""


# Speedrun runs ${...} as JavaScript when a } comes before the next $; \\${...} it keeps as text
SPEEDRUN_KEEPS = {
    "${x}": "\\${x}",
    "${fetch('http://x')}": "\\${fetch('http://x')}",
    "\\${x}": "\\\\${x}",
    "a${b}$c}": "a\\${b}$c}",
    "${a}${b}": "\\${a}\\${b}",
    "${}": "\\${}",
    "$5 {x}": "$5 {x}",
    "${a$}": "${a$}",  # a script ends at the next $
    "${a$": "${a$",
    "$}{": "$}{",
}


SHAPES = {"inputText": lambda t: {"inputText": t}, "id": lambda t: {"tapOn": {"id": t}},
          "text": lambda t: {"tapOn": {"text": t}}, "see": lambda t: {"assertVisible": {"text": t}},
          "scroll": lambda t: {"scrollUntilVisible": {"element": {"text": t}, "direction": "DOWN"}}}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("text", SPEEDRUN_KEEPS)
def test_flow_keeps_each_dollar_brace_as_text(text, shape):
    cmd = SHAPES[shape](text)
    y = flow([cmd])
    key = "inputText" if shape == "inputText" else "id" if shape == "id" else "text"
    assert f"{key}: {SPEEDRUN_KEEPS[text]}\n" in y.replace("- ", "  ") and speedrun_refuses(y) == ""
    assert speedrun_reads(yaml.safe_load(y)) == [cmd]


def test_a_tuple_is_written_like_a_list():
    assert flow([{"inputText": ("${x}",)}]) == "- inputText:\n  - \\${x}\n"


@pytest.mark.parametrize("sel", [{"text": "${a}", "id": "${b}"}, {"text": "${a$", "id": "}x"}])
def test_a_selector_log_line_runs_no_script(sel):
    """Speedrun evaluates its log line too ("text", id: id): a ${ its own text closes with a $ stays closed."""
    y = flow([{"tapOn": sel}])
    assert speedrun_refuses(y) == "" and speedrun_reads(yaml.safe_load(y)) == [{"tapOn": sel}]


@pytest.mark.parametrize("text", ["${x", "a${b$c}${", "${x}${y", "\\${x"])
def test_a_dollar_brace_with_no_close_is_refused_before_speedrun_runs(text, tmp_path):
    """Kept as text in its own field, but Speedrun's log line ("text", id: x) may close it with the next field."""
    stub = tmp_path / "speedrun"
    stub.write_text(f"#!/bin/sh\necho ran >> {tmp_path / 'ran'}\n")
    stub.chmod(0o755)
    res = SpeedrunDriver(str(stub), tmp_path / "srhome").do([{"inputText": text}])
    assert not res.ok and "JavaScript" in res.message and not (tmp_path / "ran").exists()


def test_the_sim_refuses_a_dollar_brace_speedrun_would_run():
    for y in ("- inputText: ${x}\n", "- tapOn:\n    id: a${b}\n",
              "- tapOn:\n    text: ${fetch(1)//\n    id: \"}\"\n"):  # the log line closes it: "${fetch(1)//", id: }
        assert "JavaScript" in speedrun_refuses(y), y
    assert speedrun_refuses("- inputText: ${x\n- inputText: \\${x\n") == ""


def test_the_sim_refuses_what_speedrun_refuses():
    """The shared dump (Maestro reads it fine) writes these the way Speedrun's reader refuses or misreads."""
    for text in ("a" + chr(0x85) + "b", "a" + chr(7) + "b", "a" + chr(0x0B) + "b", "a\nb", "a" + chr(0x2028) + "b"):
        assert speedrun_refuses(dump([{"tapOn": {"text": text}}])), repr(text)
    assert speedrun_refuses('- tapOn:\n    text: "a\\\\\\Nb"\n')
    assert not speedrun_refuses('- tapOn:\n    text: "a\\\\Nb"\n')
    assert speedrun_refuses("- tapOn:\n    text: user@2x.png\n")
    assert speedrun_refuses(dump([{"tapOn": {"text": "x"}}] * 2))  # the same dict twice: &id001 / *id001
    for flow_text in ("- tapOn: !!str x\n", "- tapOn:\n    text: a\n    text: b\n", "-\ttapOn: x\n"):
        assert speedrun_refuses(flow_text), flow_text


def test_a_lone_utf16_half_is_refused_before_speedrun_runs(tmp_path):
    stub = tmp_path / "speedrun"
    stub.write_text(f"#!/bin/sh\necho ran >> {tmp_path / 'ran'}\n")
    stub.chmod(0o755)
    d = SpeedrunDriver(str(stub), tmp_path / "srhome")
    res = d.do([{"tapOn": {"text": "a" + chr(0xD800) + "b"}}])
    assert not res.ok and "U+D800" in res.message and not (tmp_path / "ran").exists()


def test_flow_writes_no_anchor_and_refuses_a_key_speedrun_cannot_read():
    tap = {"tapOn": {"text": "x"}}
    assert flow([tap, tap]) == "- tapOn:\n    text: x\n- tapOn:\n    text: x\n"
    assert flow([{"k" * 64: "x"}]) == "- " + "k" * 64 + ": x\n"
    for key in ("a\nb", "", "k" * 65, "k" * 123, "@2", "a b", 1, None):
        with pytest.raises(ValueError, match="a word of letters, digits and _"):
            flow([{"tapOn": {key: "x"}}])


def test_a_typed_emoji_written_as_two_utf16_halves_is_one_character():
    from journeys.actions import to_commands
    cmd, = to_commands([{"type": yaml.safe_load('"\\uD83D\\uDE00"')}])
    assert cmd == {"inputText": chr(0x1F600)} and flow([cmd]) == '- inputText: "\\U0001F600"\n'


def test_the_sim_speedrun_do_fails_a_flow_speedrun_refuses(tmp_path):
    from phone_sim import Phone
    app = {"app": "com.example.app", "start": "HOME", "screens": {"HOME": {"elements": [
        {"kind": "Button", "text": "user@2x.png"}]}}}
    res = Phone(app).speedrun("do", "-", stdin="- tapOn:\n    text: user@2x.png\n")
    assert res.returncode == 1 and "No element @N" in res.stderr
