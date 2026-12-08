import importlib.util
import pathlib
import sys
import threading
import time
import types
import unittest
from unittest import mock


MODULE_PATH = (pathlib.Path(__file__).resolve().parent.parent / "klippy"
               / "kinematics" / "extruder.py")
spec = importlib.util.spec_from_file_location("test_extruder", MODULE_PATH)
extruder = importlib.util.module_from_spec(spec)
with mock.patch.dict(sys.modules, {"stepper": mock.Mock(),
                                  "chelper": mock.Mock()}):
    spec.loader.exec_module(extruder)
gcode_spec = importlib.util.spec_from_file_location(
    "test_gcode", MODULE_PATH.parent.parent / "gcode.py")
gcode = importlib.util.module_from_spec(gcode_spec)
gcode_spec.loader.exec_module(gcode)


class FakePrinter:
    def __init__(self):
        self.handlers = {}

    def register_event_handler(self, event, callback):
        self.handlers.setdefault(event, []).append(callback)

    def send_event(self, event):
        for callback in self.handlers.get(event, []):
            callback()

    def invoke_shutdown(self, message):
        self.shutdown_message = message
        self.send_event("klippy:shutdown")


class AsyncGPIOShutdownTests(unittest.TestCase):
    def setUp(self):
        self.gpio = types.ModuleType("RPi.GPIO")
        self.gpio.BCM = 11
        self.gpio.OUT = 1
        self.gpio.LOW = 0
        self.gpio.HIGH = 1
        self.gpio.setmode = mock.Mock()
        self.gpio.setwarnings = mock.Mock()
        self.gpio.setup = mock.Mock()
        self.gpio.output = mock.Mock()
        self.gpio.cleanup = mock.Mock()
        rpi = types.ModuleType("RPi")
        rpi.GPIO = self.gpio
        patcher = mock.patch.dict(sys.modules, {"RPi": rpi,
                                               "RPi.GPIO": self.gpio})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.printer = FakePrinter()

    def make_controller(self, pin):
        controller = extruder.AsyncGPIOController(self.printer)
        self.addCleanup(controller.shutdown)
        controller.setup_pin(pin)
        controller._print_time_to_wall_time = lambda print_time: print_time
        return controller

    def test_shutdown_cancels_pending_and_lowers_each_controller(self):
        first = self.make_controller(17)
        second = self.make_controller(27)
        self.assertIsNot(first._thread, second._thread)
        first.schedule(17, 1, time.monotonic() + 60)
        second.schedule(27, 1, time.monotonic() + 60)

        dispatch = types.SimpleNamespace(printer=self.printer)
        gcode.GCodeDispatch.cmd_M112(dispatch, None)
        self.assertEqual(self.printer.shutdown_message,
                         "Shutdown due to M112 command")
        first.schedule(17, 1, time.monotonic())
        self.printer.send_event("klippy:shutdown")
        self.assertEqual(self.gpio.output.call_args_list,
                         [mock.call(17, 0), mock.call(27, 0)])
        self.assertEqual(first._pending[17], [])
        self.assertEqual(second._pending[27], [])

        self.printer.send_event("klippy:disconnect")
        self.printer.send_event("klippy:disconnect")
        self.assertEqual(self.gpio.cleanup.call_args_list,
                         [mock.call(17), mock.call(27)])

    def test_shutdown_logs_gpio_failure(self):
        self.make_controller(17)
        self.gpio.output.side_effect = RuntimeError("GPIO failure")
        with self.assertLogs(level="ERROR") as captured:
            self.printer.send_event("klippy:shutdown")
        self.assertIn("GPIO failure", captured.output[0])

    def test_shutdown_waits_for_inflight_write_then_drives_low(self):
        controller = self.make_controller(17)
        high_started = threading.Event()
        release_high = threading.Event()
        self.addCleanup(release_high.set)
        shutdown_done = threading.Event()

        def output(pin, value):
            if value == 1:
                high_started.set()
                if not release_high.wait(2):
                    raise RuntimeError("test timed out waiting to release GPIO")

        self.gpio.output.side_effect = output
        controller.schedule(17, 1, time.monotonic())
        self.assertTrue(high_started.wait(2))

        def shutdown():
            self.printer.send_event("klippy:shutdown")
            shutdown_done.set()

        thread = threading.Thread(target=shutdown)
        thread.start()
        try:
            self.assertFalse(shutdown_done.wait(0.05))
        finally:
            release_high.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertTrue(shutdown_done.is_set())
        self.assertEqual(self.gpio.output.call_args_list,
                         [mock.call(17, 1), mock.call(17, 0)])

    def test_disconnecting_one_controller_only_cleans_its_pin(self):
        first = self.make_controller(17)
        second = self.make_controller(27)
        first.shutdown()
        self.gpio.cleanup.assert_called_once_with(17)
        fired = threading.Event()
        self.gpio.output.side_effect = lambda pin, value: fired.set()
        second.schedule(27, 1, time.monotonic())
        self.assertTrue(fired.wait(2))
        self.gpio.output.assert_any_call(27, 1)

    def test_inverted_config_motion_and_shutdown(self):
        self.assertEqual(extruder._parse_gpio_bcm("!gpio27"), (27, True))
        toolhead = mock.Mock()
        toolhead.get_max_velocity.return_value = (300., 3000.)
        gcode_dispatch = mock.Mock()
        self.printer.lookup_object = lambda name: {
            "toolhead": toolhead, "gcode": gcode_dispatch}[name]
        self.printer.load_object = mock.Mock(return_value=mock.Mock())

        def make_extruder(name, pin):
            config = mock.Mock()
            config.get_printer.return_value = self.printer
            config.get_name.return_value = name
            config.get.side_effect = lambda key, default=None: (
                pin if key == "extrude_motion_pin" else default)
            config.getfloat.side_effect = lambda key, default=None, **kwargs: (
                {"nozzle_diameter": 0.4, "filament_diameter": 1.75}.get(
                    key, default))
            result = extruder.PrinterExtruder(config, 0)
            self.addCleanup(result._async_gpio.shutdown)
            result._async_gpio._print_time_to_wall_time = lambda pt: pt
            return result

        normal = make_extruder("extruder", "gpio17")
        inverted = make_extruder("extruder1", "!rpi:gpio27")
        self.assertEqual(self.gpio.setup.call_args_list, [
            mock.call(17, self.gpio.OUT, initial=self.gpio.LOW),
            mock.call(27, self.gpio.OUT, initial=self.gpio.HIGH)])
        fired = threading.Event()
        self.gpio.output.side_effect = lambda pin, value: fired.set()
        move = types.SimpleNamespace(
            axes_r=[0., 0., 0., 1.], axes_d=[1., 0., 0., 1.],
            accel=1., start_v=0., cruise_v=1., accel_t=0.1, cruise_t=0.1,
            decel_t=0.1, start_pos=[0.] * 4, end_pos=[0.] * 4)
        for instance, pin, active in ((normal, 17, 1), (inverted, 27, 0)):
            for distance, expected in ((1., active), (-1., 1 - active)):
                fired.clear()
                move.axes_d[3] = distance
                instance.process_move(time.monotonic(), move, 3)
                self.assertTrue(fired.wait(2))
                self.gpio.output.assert_any_call(pin, expected)

        self.printer.send_event("klippy:shutdown")
        self.assertEqual(self.gpio.output.call_args_list[-2:],
                         [mock.call(17, 0), mock.call(27, 1)])

    def test_inverted_debounce_uses_logical_values(self):
        controller = extruder.AsyncGPIOController(self.printer)
        self.addCleanup(controller.shutdown)
        controller.setup_pin(27, invert=True)
        controller._print_time_to_wall_time = lambda pt: pt
        later = time.monotonic() + 60
        controller.schedule(27, 0, later)
        controller.schedule(27, 1, later + 0.1)
        with controller._cond:
            self.assertEqual(controller._pending[27], [])
        self.gpio.output.assert_not_called()


if __name__ == "__main__":
    unittest.main()
