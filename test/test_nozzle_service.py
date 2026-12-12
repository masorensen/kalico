# [nozzle_service] holds the K2's cutter, wastebin and nozzle clean for a
# printer whose CFS has another driver than [box]. Its motions are box.py's:
# each one is checked against box.py's own, move for move.
import pathlib
import sys
from contextlib import contextmanager

import pytest

# The modules import their siblings as extras.*, as Klipper loads them.
sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "klippy"))
from extras import box as box_module  # noqa: E402
from extras import (
    motor_control,  # noqa: E402
    nozzle_service,  # noqa: E402
)

# [box]'s options in Kalico's config/k2/box.cfg, with a calibrated cutter.
OPTIONS = {
    "wastebin_pos_x": 133.0,
    "wastebin_pos_y": 378.0,
    "wastebin_approach_y": 350.0,
    "clean_pad_left_x": 154.0,
    "clean_pad_right_x": 166.0,
    "clean_pad_front_y": 367.0,
    "clean_pad_passes": 1,
    "travel_velocity": 18000.0,
    "z_velocity": 600.0,
    "clean_velocity": 9000.0,
    "pre_cut_pos_x": 10.0,
    "cut_pos_x": -7.6,
    "cut_pos_y": 200.0,
    "cut_velocity": 30000.0,
    "cut_accel": 6000.0,
    "retract_velocity": 3000.0,
}
LIMITS = {
    "max_velocity": 800.0,
    "max_accel": 20000.0,
    "minimum_cruise_ratio": 0.5,
    "square_corner_velocity": 10.0,
}


MISSING = object()


class GcodeError(Exception):
    pass


class Gcode:
    error = GcodeError

    def __init__(self, log):
        self.log = log
        self.commands = {}

    def register_command(self, name, handler, desc=None):
        assert name not in self.commands
        self.commands[name] = handler

    def run_script_from_command(self, script):
        self.log.append(script)

    def respond_info(self, msg):
        self.log.append("info: " + msg)

    def respond_raw(self, msg):
        self.log.append("raw: " + msg)


class Gcmd:
    error = GcodeError

    def __init__(self, gcode, **params):
        self.gcode = gcode
        self.params = params

    def get_int(self, name, default=None, minval=None, maxval=None):
        return int(self.params.get(name, default))

    def respond_info(self, msg):
        self.gcode.respond_info(msg)


class Reactor:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def pause(self, waketime):
        self.now = max(self.now + 0.01, waketime)


class Toolhead:
    def __init__(self, log, position, homed="xyz"):
        self.log = log
        self.position = list(position) + [0.0]
        self.homed = homed

    def get_status(self, eventtime):
        return dict(LIMITS, homed_axes=self.homed)

    def get_position(self):
        return list(self.position)

    def wait_moves(self):
        self.log.append("wait")


class Zone:
    """Records each service move, and moves the toolhead there."""

    def __init__(self, log, toolhead, on_move=None):
        self.log = log
        self.toolhead = toolhead
        self.on_move = on_move
        self.x_min = None

    def service_position(self):
        return self.toolhead.get_position()

    def service_move(self, x=None, y=None, velocity=None):
        for axis, value in enumerate((x, y)):
            if value is not None:
                self.toolhead.position[axis] = value
        self.log.append(("move", x, y, velocity, self.x_min))
        if self.on_move is not None:
            self.on_move(x, y)

    def manual_move(self, coord, speed):
        self.log.append(("manual", tuple(coord), speed))

    @contextmanager
    def widened_x_min(self, minimum):
        self.x_min = minimum
        try:
            yield
        finally:
            self.x_min = None


class Sensor:
    def __init__(self, detected):
        self.detected = detected

    def get_status(self, eventtime):
        return {"filament_detected": self.detected}


class Heater:
    def __init__(self, temperature):
        self.temperature = temperature

    def get_status(self, eventtime):
        return {"temperature": self.temperature}


class Extruder:
    def __init__(self, temperature):
        self.heater = Heater(temperature)

    def get_heater(self):
        return self.heater


class Pins:
    def __init__(self):
        self.shared = []

    def allow_multi_use_pin(self, pin):
        self.shared.append(pin)


class Buttons:
    def __init__(self):
        self.registered = {}

    def register_buttons(self, pins, callback):
        self.registered[tuple(pins)] = callback


class Printer:
    command_error = GcodeError

    def __init__(
        self,
        position=(100.0, 100.0, 10.0),
        homed="xyz",
        filament=True,
        temperature=220.0,
        sensor="filament_switch_sensor filament_sensor",
    ):
        self.log = []
        self.reactor = Reactor()
        self.toolhead = Toolhead(self.log, position, homed)
        self.zone = Zone(self.log, self.toolhead)
        self.buttons = Buttons()
        self.objects = {
            "gcode": Gcode(self.log),
            "toolhead": self.toolhead,
            "extended_zone_transform": self.zone,
            "pins": Pins(),
            "extruder": Extruder(temperature),
            sensor: Sensor(filament),
        }

    def get_reactor(self):
        return self.reactor

    def lookup_object(self, name, default=MISSING):
        if name in self.objects:
            return self.objects[name]
        if default is MISSING:
            raise KeyError(name)
        return default

    def load_object(self, config, name):
        assert name == "buttons"
        return self.buttons


class Config:
    class error(Exception):
        pass

    def __init__(self, printer, options=None, sections=()):
        self.printer = printer
        self.options = dict(OPTIONS if options is None else options)
        self.sections = set(sections)

    def get_printer(self):
        return self.printer

    def has_section(self, name):
        return name in self.sections

    def get(self, name, default=None):
        return self.options.get(name, default)

    def getfloat(self, name, default=None, above=None):
        value = self.options.get(name, default)
        return None if value is None else float(value)

    def getint(self, name, default=None, minval=None):
        return int(self.options.get(name, default))


def service(printer=None, **config):
    printer = printer or Printer()
    made = nozzle_service.load_config(Config(printer, **config))
    # The cutter's sensor reads "in standby" until a stroke presses it.
    made._cut_sensor_callback(0.0, True)
    return made, printer


def box_twin(printer):
    """box.py's Box with the same positions, on the same fakes."""
    twin = box_module.Box.__new__(box_module.Box)
    twin.printer = printer
    twin.reactor = printer.reactor
    twin.gcode = printer.objects["gcode"]
    made, _ = service(Printer())
    for name in (
        "wastebin_x",
        "wastebin_y",
        "wastebin_approach_x",
        "wastebin_approach_y",
        "clean_pad_left_x",
        "clean_pad_right_x",
        "clean_pad_front_y",
        "clean_pad_passes",
        "travel_velocity",
        "z_velocity",
        "clean_velocity",
        "pre_cut_x",
        "cut_x",
        "cut_y",
        "cut_velocity",
        "cut_accel",
        "retract_velocity",
    ):
        setattr(twin, name, getattr(made, name))
    twin.cut_sensor_state = True
    return twin


def moves(log):
    return [entry for entry in log if isinstance(entry, tuple)]


def same_but_for_names(ours, theirs):
    """The two logs, with each module's own saved-state name and console
    prefix taken out."""

    def plain(entry):
        if not isinstance(entry, str):
            return entry
        return entry.replace("_nozzle_service_", "_box_").replace(
            "[NOZZLE]: ", "[BOX]: "
        )

    return [plain(e) for e in ours] == [plain(e) for e in theirs]


# --- The cut ---------------------------------------------------------------


def test_given_filament_when_cut_then_the_lever_is_struck_past_x_min_once():
    # Given filament at the printhead and a cutter that springs back
    made, printer = service()

    # When the filament is cut
    made.cmd_cut(Gcmd(printer.objects["gcode"]))

    # Then the toolhead stages at the pre-cut point, strikes the lever at
    # cut_pos_x with X travel widened past it, and returns
    assert moves(printer.log) == [
        ("move", 10.0, 200.0, 18000.0, -12.6),
        ("move", -7.6, None, 30000.0, -12.6),
        ("move", 10.0, None, 18000.0, -12.6),
    ]
    # And the widened X travel ends with the cut
    assert printer.zone.x_min is None
    # And the motion limits and G-code state are put back
    assert printer.log[-1] == (
        "RESTORE_GCODE_STATE NAME=_nozzle_service_cut_limits MOVE=0"
    )


def test_given_no_filament_when_cut_then_nothing_moves_unless_forced():
    # Given no filament at the printhead
    made, printer = service(Printer(filament=False))

    # When the filament is cut
    made.cmd_cut(Gcmd(printer.objects["gcode"]))

    # Then nothing moves
    assert moves(printer.log) == []

    # When the cut is forced
    made.cmd_cut(Gcmd(printer.objects["gcode"], FORCE=1))

    # Then the lever is struck
    assert ("move", -7.6, None, 30000.0, -12.6) in printer.log


def test_given_no_calibrated_cut_position_when_cut_then_it_is_refused():
    # Given a config with no cut_pos_x (CALIBRATE_CUT_POS has not run)
    options = {k: v for k, v in OPTIONS.items() if k != "cut_pos_x"}
    made, printer = service(options=options)

    # When the filament is cut, then it is refused and nothing moves
    with pytest.raises(GcodeError, match="cut_pos_x is not defined"):
        made.cmd_cut(Gcmd(printer.objects["gcode"]))
    assert moves(printer.log) == []


def test_given_a_pressed_cutter_when_cut_then_the_lever_is_not_struck():
    # Given a cutter whose sensor does not read "in standby"
    made, printer = service()
    made._cut_sensor_callback(0.0, False)

    # When the filament is cut, then it stops at the pre-cut point
    with pytest.raises(GcodeError, match="Cut sensor is not in standby"):
        made.cmd_cut(Gcmd(printer.objects["gcode"]))
    assert moves(printer.log) == [("move", 10.0, 200.0, 18000.0, -12.6)]
    assert printer.zone.x_min is None


def test_given_a_cutter_that_stays_pressed_when_cut_then_three_strokes():
    # Given a cutter that a stroke presses and that never springs back
    made, printer = service()
    printer.zone.on_move = lambda x, y: (
        made._cut_sensor_callback(0.0, False) if x == -7.6 else None
    )

    # When the filament is cut
    made.cmd_cut(Gcmd(printer.objects["gcode"]))

    # Then the lever is struck three times, and a warning says so
    assert moves(printer.log).count(("move", -7.6, None, 30000.0, -12.6)) == 3
    assert any(
        "Cut attempts exhausted" in entry
        for entry in printer.log
        if isinstance(entry, str)
    )


def test_given_a_nozzle_near_the_bed_when_cut_then_z_lifts_and_returns():
    # Given a nozzle 0.4 mm above the bed
    made, printer = service(Printer(position=(100.0, 100.0, 0.4)))

    # When the filament is cut
    made.cmd_cut(Gcmd(printer.objects["gcode"]))

    # Then Z lifts to 2 mm before the travel and returns after it
    lift = printer.log.index("G0 Z2.000 F600")
    back = printer.log.index("G0 Z0.400 F600")
    travel = printer.log.index(("move", 10.0, 200.0, 18000.0, -12.6))
    assert lift < travel < back


# --- The wastebin and the clean --------------------------------------------


def test_given_a_nozzle_over_the_bed_when_parked_then_the_flap_is_struck_in_x():
    # Given a nozzle over the bed
    made, printer = service()

    # When it goes to the wastebin
    made.cmd_wastebin(Gcmd(printer.objects["gcode"]))

    # Then it stages right of and in front of the bin, climbs Y, and makes
    # the X stroke at the clean speed
    assert moves(printer.log) == [
        ("move", 160.0, 350.0, 18000.0, None),
        ("move", None, 378.0, 18000.0, None),
        ("move", 133.0, None, 9000.0, None),
    ]


def test_given_a_nozzle_at_the_wastebin_when_parked_then_nothing_moves():
    # Given a nozzle already at the wastebin
    made, printer = service(Printer(position=(133.0, 378.0, 10.0)))

    # When it goes to the wastebin, then nothing moves
    made.cmd_wastebin(Gcmd(printer.objects["gcode"]))
    assert moves(printer.log) == []


def test_given_unhomed_xy_when_parked_then_it_homes_first():
    # Given X and Y not homed
    made, printer = service(Printer(homed=""))

    # When it goes to the wastebin, then XY home first
    made.cmd_wastebin(Gcmd(printer.objects["gcode"]))
    assert printer.log[0] == "HOME_IF_NEEDED AXIS=XY"


def test_given_a_clean_then_it_stays_on_the_pad_and_ends_at_the_wastebin():
    # Given a nozzle over the bed
    made, printer = service()

    # When the nozzle is cleaned
    made.cmd_nozzle_clean(Gcmd(printer.objects["gcode"]))

    # Then every move after the approach is between the bin and the pad's
    # right edge, behind the pad's front edge
    after = moves(printer.log)[3:]
    assert after
    for _kind, x, y, _velocity, _x_min in after:
        assert x is None or 133.0 <= x <= 166.0
        assert y is None or 367.0 <= y <= 378.0
    # And it ends at the wastebin
    assert printer.toolhead.position[:2] == [133.0, 378.0]


def test_given_return_when_cleaned_then_it_goes_back_where_it_started():
    # Given a nozzle over the bed
    made, printer = service()

    # When the nozzle is cleaned with RETURN=1
    made.cmd_nozzle_clean(Gcmd(printer.objects["gcode"], RETURN=1))

    # Then the last move is back to the start
    assert moves(printer.log)[-1] == ("manual", (100.0, 100.0, 10.0), 300.0)


# --- In step with box.py ----------------------------------------------------


@pytest.mark.parametrize(
    "motion, position",
    [
        ("cut_filament", (100.0, 100.0, 10.0)),
        ("cut_filament", (100.0, 100.0, 0.4)),
        ("move_to_wastebin", (100.0, 100.0, 10.0)),
        ("move_to_wastebin", (200.0, 378.0, 10.0)),
        ("nozzle_clean", (100.0, 100.0, 10.0)),
    ],
)
def test_each_motion_is_box_pys_own_move_for_move(
    motion, position, monkeypatch
):
    # Given the same printer for each module, and the same wipe phase
    monkeypatch.setattr(
        nozzle_service.NozzleService, "_wipe_phase", staticmethod(lambda: 1.0)
    )
    monkeypatch.setattr(
        box_module.Box, "_wipe_phase", staticmethod(lambda: 1.0)
    )
    made, ours = service(Printer(position=position))
    theirs = Printer(position=position)
    twin = box_twin(theirs)

    # When each one runs the motion
    getattr(made, motion)()
    getattr(twin, motion)()

    # Then the G-code and the moves are the same
    assert moves(ours.log)
    assert same_but_for_names(ours.log, theirs.log)


# --- What else it owes ------------------------------------------------------


def test_it_takes_the_names_kalicos_k2_config_and_homing_call():
    # Given a printer with [nozzle_service]
    made, printer = service()

    # Then it registers [box]'s three commands, and the cutter's sensor pin
    assert set(printer.objects["gcode"].commands) == {
        "BOX_CUT",
        "NOZZLE_CLEAN",
        "BOX_GO_TO_WASTEBIN",
    }
    assert ("!nozzle_mcu:PB9",) in printer.buttons.registered


def test_given_box_in_the_config_then_it_refuses_to_load():
    # Given a config that still has [box]
    with pytest.raises(Config.error, match=r"\[nozzle_service\] and \[box\]"):
        nozzle_service.load_config(Config(Printer(), sections=["box"]))


def test_it_never_looks_up_the_rs485_line():
    # Given a printer with no [serial_485] object at all
    made, printer = service()

    # When every motion runs, then none of them needs it
    made.cut_filament()
    made.nozzle_clean()
    assert "serial_485 serial485" not in printer.objects


def test_given_another_drivers_sensor_name_then_the_cut_reads_that_sensor():
    # Given a printhead sensor that another driver owns, with no filament
    printer = Printer(filament=False, sensor="filament_switch_sensor tool")
    options = dict(OPTIONS, filament_sensor="filament_switch_sensor tool")
    made, _ = service(printer, options=options)

    # When the filament is cut, then it is skipped: the sensor was read
    made.cut_filament()
    assert moves(printer.log) == []
    assert made.get_filament_sensor_state() == (False, None)


def test_cut_calibration_finds_the_cutter_in_either_section():
    # Given a printer with [nozzle_service] and no [box]
    made, printer = service()
    printer.objects["nozzle_service"] = made
    helper = motor_control.MotorCutCalibrationHelper.__new__(
        motor_control.MotorCutCalibrationHelper
    )
    helper.printer = printer

    # Then CALIBRATE_CUT_POS takes its cutter from it, and saves cut_pos_x
    # to its section
    assert helper._cutter() is made
    assert made.config_section == "nozzle_service"
    assert made.get_cut_calibration_config()["cut_pos_x"] == -7.6

    # Given a printer with [box]
    printer.objects["box"] = box_twin(printer)

    # Then CALIBRATE_CUT_POS takes [box], as before
    assert helper._cutter() is printer.objects["box"]
    assert getattr(helper._cutter(), "config_section", "box") == "box"
