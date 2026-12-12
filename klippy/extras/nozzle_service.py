# Copyright (C) 2026  36573259+Jacob10383@users.noreply.github.com
# Copyright (C) 2026  12532193+masorensen@users.noreply.github.com
# This file may be distributed under the terms of the GNU GPLv3 license.
"""The K2's cutter, wastebin and nozzle clean, without the CFS.

``[box]`` drives the CFS and also owns these three motions. A printer whose
CFS has another driver (AFC, through ``[serial_485]``) cannot load ``[box]``:
two drivers must not address one CFS. ``[nozzle_service]`` holds the motions
alone, copied from ``box.py`` and kept in step with it. It takes ``[box]``'s
option names and registers ``[box]``'s command names (``BOX_CUT``,
``NOZZLE_CLEAN``, ``BOX_GO_TO_WASTEBIN``), so Kalico's K2 config, homing's
``NOZZLE_CLEAN`` and ``CALIBRATE_CUT_POS`` work with either section.

It sends nothing on the RS-485 line.
"""

import logging
import math
import random
from contextlib import contextmanager

from extras.motion_limits import saved_motion, set_service_motion

CLEAN_LIMIT_VELOCITY = 800
CLEAN_LIMIT_ACCEL = 10000
CLEAN_MINIMUM_CRUISE_RATIO = 0.5
CLEAN_LIMIT_SCV = 5
CLEAN_SERPENTINE_Y_STEP = 2.0
CLEAN_SCRAPER_PASSES = 3

CUT_SAFE_Z = 2.0
CUT_LIMIT_VELOCITY = 800
CUT_LIMIT_CRUISE = 1.0 / 3.0
CUT_LIMIT_SCV = 10
CUT_RETURN_WAIT = 3.0
CUT_RETRY_SETTLE = 0.15
CUT_POST_RETRACT_MM = 3.0
CUT_MIN_EXTRUDE_TEMP = 170

CUT_SENSOR_PIN = "nozzle_mcu:PB9"


class NozzleServiceError(Exception):
    pass


def _klog(msg, *args, level=logging.info):
    level("nozzle_service: " + msg, *args)


class NozzleService:
    CONSOLE_PREFIX = "[NOZZLE]: "
    # Where CALIBRATE_CUT_POS saves cut_pos_x.
    config_section = "nozzle_service"

    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        if config.has_section("box"):
            raise config.error(
                "[nozzle_service] and [box] both own the cutter, the wastebin "
                "and the nozzle clean. Remove one of them.")

        # Positions are kept to 3 decimals. Service moves land within 1e-9
        # of their target, well inside the 1e-6 "already at the wastebin"
        # test.
        self.wastebin_x = round(config.getfloat("wastebin_pos_x", 133.0), 3)
        self.wastebin_y = round(config.getfloat("wastebin_pos_y", 378.0), 3)
        # Staging point for the climb to the wastebin row; must sit right of
        # and in front of the bin so the flap is only ever struck in -X.
        self.wastebin_approach_x = round(
            config.getfloat("wastebin_approach_x", 160.0), 3)
        self.wastebin_approach_y = round(
            config.getfloat("wastebin_approach_y", 350.0), 3)
        if (self.wastebin_approach_x <= self.wastebin_x
                or self.wastebin_approach_y >= self.wastebin_y):
            raise config.error(
                "wastebin_approach_x must be greater than wastebin_pos_x and "
                "wastebin_approach_y less than wastebin_pos_y")
        # The pad's back edge is the wastebin row the scraper passes run on.
        self.clean_pad_left_x = config.getfloat("clean_pad_left_x", 154.0)
        self.clean_pad_right_x = config.getfloat("clean_pad_right_x", 166.0)
        self.clean_pad_front_y = config.getfloat("clean_pad_front_y", 367.0)
        self.clean_pad_passes = config.getint(
            "clean_pad_passes", 1, minval=1)
        if (self.clean_pad_left_x >= self.clean_pad_right_x
                or self.clean_pad_front_y >= self.wastebin_y):
            raise config.error("Invalid clean pad boundaries")
        self.travel_velocity = config.getfloat(
            "travel_velocity", 18000.0, above=0.0)
        self.z_velocity = config.getfloat(
            "z_velocity", 600.0, above=0.0)
        self.clean_velocity = config.getfloat(
            "clean_velocity", 12000.0, above=0.0)
        self.pre_cut_x = config.getfloat("pre_cut_pos_x", 10.0)
        self.cut_x = config.getfloat("cut_pos_x", None)
        self.cut_y = config.getfloat("cut_pos_y", 200.0)
        self.cut_velocity = config.getfloat(
            "cut_velocity", 30000.0, above=0.0)
        self.cut_accel = config.getfloat("cut_accel", 7500.0, above=0.0)
        self.retract_velocity = config.getfloat(
            "retract_velocity", 3000.0, above=0.0)
        self.pre_cut_cal_x = config.getfloat("pre_cut_cal_pos_x", -5.0)
        self.cut_check_max_x = config.getfloat("check_cut_pos_x_max", -5.5)
        self.cut_check_min_x = config.getfloat("check_cut_pos_x_min", -9.5)
        # The printhead's filament sensor. Another CFS driver may own the
        # pin under its own name.
        self.filament_sensor_name = config.get(
            "filament_sensor", "filament_switch_sensor filament_sensor")

        pins = self.printer.lookup_object("pins")
        pins.allow_multi_use_pin(CUT_SENSOR_PIN)
        buttons = self.printer.load_object(config, "buttons")
        self.cut_sensor_state = False
        buttons.register_buttons(
            ["!" + CUT_SENSOR_PIN], self._cut_sensor_callback)

        for name, handler, description in (
                ("BOX_CUT", self.cmd_cut,
                 "Cut the filament at the printhead (FORCE=1 cuts with no "
                 "filament detected)"),
                ("NOZZLE_CLEAN", self.cmd_nozzle_clean,
                 "Scrape and wipe the nozzle at the wastebin"),
                ("BOX_GO_TO_WASTEBIN", self.cmd_wastebin,
                 "Move the nozzle over the wastebin")):
            self.gcode.register_command(name, handler, desc=description)

    # ------------------------------------------------------------------
    # What CALIBRATE_CUT_POS and callers read
    # ------------------------------------------------------------------

    def get_filament_sensor_state(self):
        try:
            sensor = self.printer.lookup_object(self.filament_sensor_name)
            status = sensor.get_status(self.reactor.monotonic())
            return bool(status["filament_detected"]), None
        except Exception as exc:
            return None, str(exc)

    def get_cut_calibration_config(self):
        return {
            "pre_cut_pos_x": self.pre_cut_x,
            "cut_pos_x": self.cut_x,
            "cut_pos_y": self.cut_y,
            "pre_cut_cal_pos_x": self.pre_cut_cal_x,
            "check_cut_pos_x_max": self.cut_check_max_x,
            "check_cut_pos_x_min": self.cut_check_min_x,
        }

    def set_cut_position(self, value):
        self.cut_x = float(value)

    def get_cut_sensor_state(self):
        return bool(self.cut_sensor_state)

    def get_status(self, eventtime):
        return {
            "cut_pos_x": self.cut_x,
            "cut_sensor": self.get_cut_sensor_state(),
        }

    # ------------------------------------------------------------------
    # G-code
    # ------------------------------------------------------------------

    def cmd_cut(self, gcmd):
        try:
            self.cut_filament(force=bool(gcmd.get_int("FORCE", 0)))
        except Exception as exc:
            raise gcmd.error(
                self.CONSOLE_PREFIX + "BOX_CUT failed: %s" % exc)

    def cmd_nozzle_clean(self, gcmd):
        # RETURN=1 ends at the exact toolhead position the clean started
        # from, as a probe's nozzle_scrubber_gcode must.
        come_back = gcmd.get_int("RETURN", 0, minval=0, maxval=1)
        toolhead = self.printer.lookup_object("toolhead")
        start = toolhead.get_position()[:3]
        self.nozzle_clean()
        if come_back:
            self._zone().manual_move(start, self.travel_velocity / 60.0)
            toolhead.wait_moves()

    def cmd_wastebin(self, gcmd):
        self.move_to_wastebin()
        self._info(gcmd, "Moved to wastebin")

    def _info(self, responder, message):
        responder.respond_info(self.CONSOLE_PREFIX + str(message))

    def _warn(self, message):
        for line in str(message).splitlines():
            self.gcode.respond_raw("!! " + self.CONSOLE_PREFIX + line)

    # ------------------------------------------------------------------
    # Cutter, cleaning, and wastebin motion (box.py's, unchanged)
    # ------------------------------------------------------------------

    def _cut_sensor_callback(self, eventtime, state):
        self.cut_sensor_state = bool(state)

    def _zone(self):
        return self.printer.lookup_object("extended_zone_transform")

    @contextmanager
    def _clean_motion(self, name):
        with saved_motion(self.printer, self.gcode, name):
            set_service_motion(
                self.gcode, CLEAN_LIMIT_VELOCITY, CLEAN_LIMIT_ACCEL,
                CLEAN_MINIMUM_CRUISE_RATIO, CLEAN_LIMIT_SCV)
            yield

    @staticmethod
    def _wipe_phase():
        """Random zig-zag phase, so the turnarounds don't land on the same
        spots of the pad every clean."""
        return random.uniform(0.0, 2.0 * math.pi)

    def nozzle_clean(self):
        toolhead = self.printer.lookup_object("toolhead")
        zone = self._zone()
        with self._clean_motion("_nozzle_service_clean_limits"):
            self.move_to_wastebin()
            left = self.clean_pad_left_x
            right = self.clean_pad_right_x
            front = self.clean_pad_front_y
            back = self.wastebin_y
            y_steps = max(
                1, int(round((back - front) / CLEAN_SERPENTINE_Y_STEP)))
            center_x = (left + right) / 2.0
            amplitude_x = (right - left) / 2.0
            segments = y_steps * 8
            zone.service_move(y=back, velocity=self.travel_velocity)
            zone.service_move(x=left, velocity=self.clean_velocity)
            for _index in range(CLEAN_SCRAPER_PASSES):
                zone.service_move(
                    x=self.wastebin_x, velocity=self.clean_velocity)
                zone.service_move(x=left, velocity=self.clean_velocity)
            # The scraper leaves the nozzle at the left edge; slide along the
            # back row to wherever this clean's zig-zag starts.
            phase = self._wipe_phase()
            zone.service_move(
                x=center_x + amplitude_x * math.cos(phase),
                velocity=self.clean_velocity)
            for pass_index in range(self.clean_pad_passes):
                direction = -1.0 if (pass_index * y_steps) % 2 else 1.0
                for index in range(1, segments + 1):
                    progress = index / float(segments)
                    x = center_x + direction * amplitude_x * math.cos(
                        math.pi * y_steps * progress + phase)
                    y = back + (front - back) * progress
                    zone.service_move(
                        x=x, y=y, velocity=self.clean_velocity)
                zone.service_move(x=center_x, velocity=self.clean_velocity)
                zone.service_move(y=back, velocity=self.clean_velocity)
            self.move_to_wastebin()
            toolhead.wait_moves()

    def move_to_wastebin(self):
        toolhead = self.printer.lookup_object("toolhead")
        homed = toolhead.get_status(
            self.reactor.monotonic()).get("homed_axes", "")
        # Cleaning may run inside HOME_IF_NEEDED during Z homing.
        if "x" not in homed or "y" not in homed:
            self.gcode.run_script_from_command("HOME_IF_NEEDED AXIS=XY")
        zone = self._zone()
        position = zone.service_position()
        if (abs(position[0] - self.wastebin_x) < 1.0e-6
                and abs(position[1] - self.wastebin_y) < 1.0e-6):
            return
        with self._clean_motion("_nozzle_service_wastebin_limits"):
            # The flapper must be struck in X. It reaches forward to about
            # Y355 left of about X140, so stage diagonally at the approach
            # point (clear at any X), climb Y in the clear X column, then
            # make the X stroke. Already at wastebin Y, only the X stroke is
            # needed. Like every flapper or pad contact, the stroke uses
            # clean_velocity.
            if abs(position[1] - self.wastebin_y) >= 1.0e-6:
                approach_x = self.wastebin_approach_x
                if abs(position[0] - approach_x) >= 1.0e-6:
                    zone.service_move(
                        x=approach_x, y=self.wastebin_approach_y,
                        velocity=self.travel_velocity)
                zone.service_move(
                    y=self.wastebin_y, velocity=self.travel_velocity)
            zone.service_move(x=self.wastebin_x, velocity=self.clean_velocity)

    def cut_filament(self, force=False):
        detected, sensor_error = self.get_filament_sensor_state()
        if not force and sensor_error is None and not detected:
            self._info(self.gcode, "No filament loaded; skipping cut")
            return
        if self.cut_x is None:
            raise NozzleServiceError(
                "cut_pos_x is not defined in [nozzle_service]")

        toolhead = self.printer.lookup_object("toolhead")
        zone = self._zone()
        with saved_motion(
                self.printer, self.gcode, "_nozzle_service_cut_limits"):
            lifted_z = self._lift_for_cut(toolhead)
            try:
                self.gcode.run_script_from_command("HOME_IF_NEEDED AXIS=XY")
                with zone.widened_x_min(self.cut_x - 5.0):
                    set_service_motion(
                        self.gcode, CUT_LIMIT_VELOCITY, self.cut_accel,
                        CUT_LIMIT_CRUISE, CUT_LIMIT_SCV)
                    self._cut_strokes(toolhead, zone)
            finally:
                if lifted_z is not None:
                    try:
                        self.gcode.run_script_from_command("G90")
                        self.gcode.run_script_from_command(
                            "G0 Z%.3f F%.0f" % (lifted_z, self.z_velocity))
                        toolhead.wait_moves()
                    except Exception:
                        _klog("failed restoring cut Z",
                              level=logging.exception)

    def _cut_strokes(self, toolhead, zone):
        zone.service_move(
            x=self.pre_cut_x, y=self.cut_y, velocity=self.travel_velocity)
        toolhead.wait_moves()
        if not self.get_cut_sensor_state():
            raise NozzleServiceError("Cut sensor is not in standby")

        self._info(self.gcode, "Cutting filament")
        returned = False
        for attempt in range(3):
            if attempt:
                self._info(self.gcode, "Cut retry %d/3" % (attempt + 1))
            zone.service_move(x=self.cut_x, velocity=self.cut_velocity)
            toolhead.wait_moves()
            zone.service_move(x=self.pre_cut_x, velocity=self.travel_velocity)
            toolhead.wait_moves()
            if self._wait_cut_return(1.0):
                returned = True
            self._cut_extruder_jog(
                toolhead, -CUT_POST_RETRACT_MM, self.retract_velocity)
            if self._wait_cut_return(CUT_RETURN_WAIT):
                returned = True
                break
            if attempt < 2:
                self._cut_extruder_jog(
                    toolhead, CUT_POST_RETRACT_MM, self.retract_velocity)
                self.reactor.pause(
                    self.reactor.monotonic() + CUT_RETRY_SETTLE)

        if not returned:
            self._warn(
                "Cut attempts exhausted and the cutter sensor did not return "
                "to standby; proceeding as configured")

    def _lift_for_cut(self, toolhead):
        status = toolhead.get_status(self.reactor.monotonic())
        if "z" not in status.get("homed_axes", ""):
            return None
        current = toolhead.get_position()[2]
        if current >= CUT_SAFE_Z:
            return None
        self.gcode.run_script_from_command("G90")
        self.gcode.run_script_from_command(
            "G0 Z%.3f F%.0f" % (CUT_SAFE_Z, self.z_velocity))
        toolhead.wait_moves()
        return current

    def _wait_cut_return(self, timeout):
        deadline = self.reactor.monotonic() + timeout
        while self.reactor.monotonic() < deadline:
            if self.get_cut_sensor_state():
                return True
            self.reactor.pause(self.reactor.monotonic() + 0.05)
        return False

    def _cut_extruder_jog(self, toolhead, distance, feed):
        extruder = self.printer.lookup_object("extruder")
        temperature = extruder.get_heater().get_status(0)["temperature"]
        if temperature <= CUT_MIN_EXTRUDE_TEMP:
            return False
        self.gcode.run_script_from_command("G92 E0")
        self.gcode.run_script_from_command(
            "G1 E%.4f F%.0f" % (distance, feed))
        toolhead.wait_moves()
        return True


def load_config(config):
    return NozzleService(config)
