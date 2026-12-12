# START_PRINT on the K2 soaks the bed by the K1C's bed warp rule when no
# heat_soak is set: 8 s for each degree of the target from cold, or for each
# degree left when the bed is above 75% of it, and nothing at temperature.
import configparser
import pathlib
import re

import jinja2.sandbox
import pytest

CONFIG = pathlib.Path(__file__).parent.parent / "config/k2"


def start_print(bed, target=60, **variables):
    cfg = configparser.RawConfigParser(strict=False, comment_prefixes=("#",))
    cfg.optionxform = str
    cfg.read(CONFIG / "start_print.cfg")
    # As Klipper's gcode_macro sets its templates up.
    env = jinja2.sandbox.SandboxedEnvironment(
        "{%", "%}", "{", "}", extensions=["jinja2.ext.do"]
    )
    printer = {
        "heater_bed": {"temperature": bed},
        "configfile": {
            "config": {"heater_generic chamber_heater": {"max_delta": "1.0"}}
        },
        "gcode_macro _START_PRINT_VARS": variables,
    }
    return env.from_string(cfg["gcode_macro START_PRINT"]["gcode"]).render(
        printer=printer,
        params={"BED_TEMP": str(target), "EXTRUDER_TEMP": "220"},
        action_raise_error=lambda msg: pytest.fail(msg),
    )


def soak_seconds(*args, **variables):
    [minutes] = re.findall(
        r"HEAT_SOAK MINUTES=(\S+)", start_print(*args, **variables)
    )
    return pytest.approx(float(minutes) * 60, abs=0.01)


@pytest.mark.parametrize(
    "bed, target, seconds",
    [
        (22, 60, 480),
        (22, 100, 800),
        (45, 60, 480),  # at 75%, not above it
        (50, 60, 80),
        (59.5, 60, 0),
        (60, 60, 0),
        (80, 60, 0),
        (22, 0, 0),  # an unheated bed
    ],
)
def test_the_soak_follows_the_k1c_rule(bed, target, seconds):
    assert seconds == soak_seconds(bed, target, heat_soak=0)


def test_the_rule_holds_for_overrides_written_before_it():
    assert 480 == soak_seconds(22)


def test_a_heat_soak_that_is_set_wins():
    assert 120 == soak_seconds(22, heat_soak=2)


def test_the_rule_can_be_turned_off():
    assert 0 == soak_seconds(22, heat_soak=0, bed_warp_multiplier=0)


def test_the_soak_comes_after_the_bed_is_hot_and_before_the_mesh():
    gcode = start_print(22)
    assert (
        gcode.index("TEMPERATURE_WAIT SENSOR=heater_bed")
        < gcode.index("HEAT_SOAK")
        < gcode.index("BED_MESH_CALIBRATE")
    )
