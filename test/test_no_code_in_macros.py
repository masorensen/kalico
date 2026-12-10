# This fork refuses Python templates and renders Jinja in a sandbox, so
# whoever can edit the config cannot run code as Klipper's user (root on
# the K2 Plus). Without these, a macro is a shell-command extension.
import configparser
import io

import jinja2
import pytest

from klippy import configfile
from klippy.extras import gcode_macro

# Jinja's default globals reach os through their function globals.
ESCAPE = "{ cycler.__init__.__globals__.os.popen('id').read() }"


class GCodeError(Exception):
    pass


class FakeGCode:
    error = GCodeError

    def register_command(self, *args, **kwargs):
        pass

    def respond_info(self, msg):
        pass


class FakePrinter:
    config_error = configparser.Error

    def __init__(self):
        self.gcode = FakeGCode()
        self.objects = {"gcode": self.gcode}

    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)

    def register_event_handler(self, *args):
        pass


def section(text, name="gcode_macro TEST"):
    fileconfig = configparser.RawConfigParser(strict=False)
    fileconfig.read_file(io.StringIO(text))
    return configfile.ConfigWrapper(FakePrinter(), fileconfig, {}, name)


@pytest.fixture
def macros(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = section("[gcode_macro TEST]\ngcode: G28\n")
    macros = gcode_macro.PrinterGCodeMacro(config)
    macros.printer.objects["gcode_macro"] = macros
    return macros


def test_a_python_macro_is_refused():
    config = section("[gcode_macro TEST]\ngcode:\n  !emit('G28')\n")
    with pytest.raises(configparser.Error, match="refuses Python templates"):
        config.getscript("gcode")


def test_an_included_python_file_is_refused(tmp_path):
    script = tmp_path / "macro.py"
    script.write_text("emit('G28')\n")
    config = section("[gcode_macro TEST]\ngcode: !!include %s\n" % script)
    with pytest.raises(configparser.Error, match="refuses Python templates"):
        config.getscript("gcode")


def test_an_included_gcode_file_still_loads(tmp_path):
    script = tmp_path / "macro.cfg"
    script.write_text("G28\n")
    config = section("[gcode_macro TEST]\ngcode: !!include %s\n" % script)
    assert config.getscript("gcode") == ("gcode", "G28\n")


def test_no_python_template_can_be_built(macros):
    with pytest.raises(configparser.Error, match="refused"):
        gcode_macro.Template(
            macros.printer, macros.env, "TEST:gcode", "emit('G28')", "python"
        )


def test_a_macro_cannot_reach_python_internals(macros):
    template = gcode_macro.Template(
        macros.printer, macros.env, "TEST:gcode", ESCAPE
    )
    with pytest.raises(GCodeError, match="unsafe"):
        template.render(macros.create_template_context())


def test_the_escape_runs_a_command_without_the_sandbox():
    # The payload above is a real escape: an unsandboxed environment runs id.
    env = jinja2.Environment("{%", "%}", "{", "}")
    assert "uid=" in env.from_string(ESCAPE).render()


def test_an_ordinary_macro_still_renders(macros):
    script = (
        "{% set moves = [] %}{% do moves.append(1) %}"
        "G1 X{ math.floor(2.5) } Y{ '%.1f' % 1.25 } N{ moves|length }"
        " {params.SPEED|default(30)|int}"
    )
    template = gcode_macro.Template(
        macros.printer, macros.env, "TEST:gcode", script
    )
    assert (
        template.render({**macros.create_template_context(), "params": {}})
        == "G1 X2 Y1.2 N1 30"
    )


def test_include_vars_cannot_reach_python_internals():
    env = configfile.PrinterConfig(FakeConfigPrinter()).jinja_env
    with pytest.raises(jinja2.exceptions.SecurityError):
        env.from_string(
            ESCAPE.replace("{ ", "{! ").replace(" }", " !}")
        ).render()


def test_the_bytecode_cache_is_apart_from_unsandboxed_bytecode(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    cache = gcode_macro._create_jinja_cache()
    assert cache is not None
    assert all(
        p.name.endswith("_sandboxed")
        for p in (tmp_path / ".cache/klippy").iterdir()
    )


class FakeConfigPrinter(FakePrinter):
    def __init__(self):
        super().__init__()
        self.gcode.ready_gcode_handlers = {}

    def get_start_args(self):
        return {}
