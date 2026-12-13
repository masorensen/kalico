# A print on the K2 that ran the exhaust fans ends with them at full speed for 10
# minutes, however it ends. The next print neither cuts that short nor loses the
# speed it set itself.
import ast
import configparser
import pathlib
import re
import shlex

import jinja2.sandbox
import pytest

CONFIG = pathlib.Path(__file__).parent.parent / "config/k2"
PURGE = "gcode_macro _EXHAUST_PURGE"
RUN = {"_RESET_PRINT_STATE", "_EXHAUST_PURGE", "_EXHAUST_PURGE_END"}
RUN |= {"M106", "M107"}


class K2:
    """Runs the real macros that touch the exhaust fans; ignores other commands."""

    def __init__(self, **overrides):
        self.cfg = configparser.RawConfigParser(
            strict=False,
            comment_prefixes=("#",),
            inline_comment_prefixes=("#",),
        )
        self.cfg.optionxform = str
        self.cfg.read(CONFIG / "macros.cfg")
        self.env = jinja2.sandbox.SandboxedEnvironment("{%", "%}", "{", "}")
        self.floor = {"manual_speed": 0.0}
        self.purge = {
            name[len("variable_") :]: ast.literal_eval(value)
            for name, value in self.cfg[PURGE].items()
            if name.startswith("variable_")
        } | overrides
        self.timer = None

    @property
    def speed(self):
        return self.floor["manual_speed"]

    def run(self, line):
        name, *words = shlex.split(line)
        params = {}
        for word in words:
            key, _, value = word.partition("=")
            if not value:
                key, value = word[0], word[1:]
            params[key] = value
        if name == "SET_TEMPERATURE_FAN_MANUAL_SPEED":
            self.floor["manual_speed"] = float(params["SPEED"])
        elif name == "SET_GCODE_VARIABLE" and params["MACRO"] in PURGE:
            self.purge[params["VARIABLE"]] = ast.literal_eval(params["VALUE"])
        elif name == "UPDATE_DELAYED_GCODE":
            assert params["ID"] == "_EXHAUST_PURGE_TIMER"
            self.timer = float(params["DURATION"])
        elif name in RUN:
            self.render("gcode_macro " + name, params)

    def render(self, section, params=()):
        own = self.purge if section == PURGE else {}
        gcode = self.env.from_string(self.cfg[section]["gcode"]).render(
            own,
            params=dict(params),
            printer={
                "temperature_fan_manual_floor chamber_exhaust_fans": self.floor,
                PURGE: self.purge,
            },
        )
        for line in gcode.splitlines():
            if line.strip():
                self.run(line)

    def start(self, exhaust=None):
        self.run("_RESET_PRINT_STATE")
        if exhaust is not None:
            self.run(f"M106 P3 S{exhaust}")

    def end(self):
        self.run("_RESET_PRINT_STATE KEEP_HEATED=1")

    def time_passes(self):
        self.timer = None
        self.render("delayed_gcode _EXHAUST_PURGE_TIMER")


def after_abs(**overrides):
    k2 = K2(**overrides)
    k2.start(exhaust=153)
    assert k2.speed == pytest.approx(0.6)
    k2.end()
    return k2


def test_the_fans_run_full_for_ten_minutes_then_stop():
    k2 = after_abs()
    assert (k2.speed, k2.timer) == (1.0, 600)
    k2.time_passes()
    assert k2.speed == 0
    assert k2.purge["running"] == 0


def test_orcas_own_speed_after_the_print_does_not_keep_them_on():
    k2 = after_abs()
    k2.run("M106 P3 S255")
    k2.time_passes()
    assert k2.speed == 0


def test_a_print_without_the_exhaust_fans_has_no_purge():
    k2 = K2()
    k2.start()
    k2.end()
    assert (k2.speed, k2.timer) == (0, None)


def test_the_next_print_does_not_cut_the_purge_short():
    k2 = after_abs()
    k2.start()
    assert k2.speed == 1.0
    k2.time_passes()
    assert k2.speed == 0


def test_the_next_abs_print_keeps_its_speed_when_the_purge_ends():
    k2 = after_abs()
    k2.start(exhaust=153)
    k2.time_passes()
    assert k2.speed == pytest.approx(0.6)
    k2.end()
    assert (k2.speed, k2.timer) == (1.0, 600)


def test_a_speed_left_on_by_hand_stops_when_a_print_starts():
    k2 = K2()
    k2.run("M106 P3 S100")
    k2.start()
    assert k2.speed == 0


def test_no_minutes_stops_the_fans_at_once():
    k2 = after_abs(minutes=0)
    assert (k2.speed, k2.timer) == (0, None)


def test_every_way_a_print_ends_resets_with_keep_heated():
    macros = (CONFIG / "macros.cfg").read_text()
    end = macros.split("[gcode_macro END_PRINT]")[1].split("\n[")[0]
    cancel = macros.split("[gcode_macro CANCEL_PRINT]")[1].split("\n[")[0]
    assert "_RESET_PRINT_STATE KEEP_HEATED=1" in end
    assert re.search(r"^  END_PRINT$", cancel, re.MULTILINE)
    assert (
        "on_error_gcode: _RESET_PRINT_STATE KEEP_HEATED=1"
        in (CONFIG / "printer.cfg").read_text()
    )
