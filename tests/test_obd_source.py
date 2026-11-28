"""Unit and virtual-CAN integration tests for OBDTelemetrySource."""

import threading
import time
import unittest

import can
from PyQt6.QtCore import QCoreApplication, Qt

from src.obd_bus_source import (
    OBDTelemetrySource,
    PID_ABS_LOAD,
    PID_ACCEL_PEDAL_D,
    PID_AMBIENT_AIR_TEMP,
    PID_BAROMETRIC_PRESSURE,
    PID_CATALYST_TEMP_B1S1,
    PID_COOLANT_TEMP,
    PID_CTRL_MOD_VOLTAGE,
    PID_ENGINE_LOAD,
    PID_ENGINE_RPM,
    PID_ETHANOL_PCT,
    PID_FUEL_LEVEL,
    PID_INTAKE_AIR_TEMP,
    PID_INTAKE_MAP,
    PID_MONITOR_STATUS,
    PID_RUN_TIME,
    PID_THROTTLE_POS,
    PID_TIMING_ADVANCE,
    PID_VEHICLE_SPEED,
    decode_obd_pid,
)


class TestOBDDecoder(unittest.TestCase):
    def test_decode_supported_pids(self):
        self.assertEqual(
            decode_obd_pid(0x7E8, bytes([0x03, 0x41, PID_VEHICLE_SPEED, 65, 0, 0, 0, 0])),
            (PID_VEHICLE_SPEED, 65.0),
        )
        self.assertEqual(
            decode_obd_pid(0x7E8, bytes([0x04, 0x41, PID_ENGINE_RPM, 0x1B, 0x58, 0, 0, 0])),
            (PID_ENGINE_RPM, 1750.0),
        )
        self.assertEqual(
            decode_obd_pid(0x7E8, bytes([0x03, 0x41, PID_COOLANT_TEMP, 130, 0, 0, 0, 0])),
            (PID_COOLANT_TEMP, 90.0),
        )
        self.assertAlmostEqual(
            decode_obd_pid(0x7E8, bytes([0x03, 0x41, PID_THROTTLE_POS, 255, 0, 0, 0, 0]))[1],
            100.0,
        )
        self.assertAlmostEqual(
            decode_obd_pid(0x7E8, bytes([0x03, 0x41, PID_ENGINE_LOAD, 128, 0, 0, 0, 0]))[1],
            50.196,
            places=2,
        )
        self.assertEqual(
            decode_obd_pid(0x7E9, bytes([0x03, 0x41, PID_INTAKE_AIR_TEMP, 62, 0, 0, 0, 0])),
            (PID_INTAKE_AIR_TEMP, 22.0),
        )
        self.assertAlmostEqual(
            decode_obd_pid(0x7E8, bytes([0x04, 0x41, PID_CTRL_MOD_VOLTAGE, 0x37, 0xDC, 0, 0, 0]))[1],
            14.3,
            places=2,
        )
        self.assertAlmostEqual(
            decode_obd_pid(0x7E8, bytes([0x03, 0x41, PID_FUEL_LEVEL, 128, 0, 0, 0, 0]))[1],
            50.196,
            places=2,
        )
        self.assertEqual(
            decode_obd_pid(0x7E8, bytes([0x03, 0x41, PID_AMBIENT_AIR_TEMP, 65, 0, 0, 0, 0])),
            (PID_AMBIENT_AIR_TEMP, 25.0),
        )
        self.assertEqual(
            decode_obd_pid(0x7E8, bytes([0x03, 0x41, PID_INTAKE_MAP, 101, 0, 0, 0, 0])),
            (PID_INTAKE_MAP, 101.0),
        )
        self.assertEqual(
            decode_obd_pid(0x7E8, bytes([0x03, 0x41, PID_TIMING_ADVANCE, 148, 0, 0, 0, 0])),
            (PID_TIMING_ADVANCE, 10.0),
        )
        self.assertEqual(
            decode_obd_pid(0x7E8, bytes([0x04, 0x41, PID_RUN_TIME, 0x01, 0x2C, 0, 0, 0])),
            (PID_RUN_TIME, 300.0),
        )
        self.assertEqual(
            decode_obd_pid(0x7E8, bytes([0x03, 0x41, PID_BAROMETRIC_PRESSURE, 100, 0, 0, 0, 0])),
            (PID_BAROMETRIC_PRESSURE, 100.0),
        )
        self.assertAlmostEqual(
            decode_obd_pid(0x7E8, bytes([0x04, 0x41, PID_CATALYST_TEMP_B1S1, 0x19, 0x00, 0, 0, 0]))[1],
            600.0,
            places=1,
        )
        self.assertAlmostEqual(
            decode_obd_pid(0x7E8, bytes([0x04, 0x41, PID_ABS_LOAD, 0x00, 0xFF, 0, 0, 0]))[1],
            100.0,
            places=1,
        )
        self.assertAlmostEqual(
            decode_obd_pid(0x7E8, bytes([0x03, 0x41, PID_ETHANOL_PCT, 255, 0, 0, 0, 0]))[1],
            100.0,
            places=1,
        )

    def test_ignore_non_obd_frames(self):
        self.assertIsNone(decode_obd_pid(0x102, bytes([0x0F, 0xFE, 0x10, 0, 0, 0, 0x90, 0x1C])))
        self.assertIsNone(decode_obd_pid(0x7E8, bytes([0x03, 0x49, 0x02, 0x01, 0, 0, 0, 0])))


class TestOBDVirtualBus(unittest.TestCase):
    def test_virtual_bus_polling_emits_telemetry(self):
        channel = "voltesse_obd_test"
        ecu_bus = can.Bus(interface="virtual", channel=channel)
        stop_event = threading.Event()

        def mock_ecu():
            while not stop_event.is_set():
                msg = ecu_bus.recv(timeout=0.05)
                if msg and msg.arbitration_id == 0x7DF and len(msg.data) >= 3 and msg.data[1] == 0x01:
                    pid = msg.data[2]
                    if pid == PID_VEHICLE_SPEED:
                        payload = [0x03, 0x41, pid, 72, 0, 0, 0, 0]
                    elif pid == PID_ENGINE_RPM:
                        payload = [0x04, 0x41, pid, 0x1F, 0x40, 0, 0, 0]  # 2000 RPM
                    elif pid == PID_COOLANT_TEMP:
                        payload = [0x03, 0x41, pid, 128, 0, 0, 0, 0]  # 88 C
                    elif pid == PID_ACCEL_PEDAL_D:
                        payload = [0x03, 0x41, pid, 128, 0, 0, 0, 0]  # ~50.2%
                    elif pid == PID_FUEL_LEVEL:
                        payload = [0x03, 0x41, pid, 204, 0, 0, 0, 0]  # 80.0%
                    elif pid == PID_MONITOR_STATUS:
                        payload = [0x06, 0x41, pid, 0x82, 0, 0, 0, 0]  # MIL ON, 2 DTCs
                    elif pid == PID_INTAKE_MAP:
                        payload = [0x03, 0x41, pid, 95, 0, 0, 0, 0]
                    else:
                        continue
                    ecu_bus.send(can.Message(arbitration_id=0x7E8, data=payload, is_extended_id=False))

        ecu_thread = threading.Thread(target=mock_ecu, daemon=True)
        ecu_thread.start()

        app = QCoreApplication.instance() or QCoreApplication([])
        received = []
        source = OBDTelemetrySource(
            interface="virtual",
            channel=channel,
            poll_pids=[
                PID_VEHICLE_SPEED,
                PID_ENGINE_RPM,
                PID_COOLANT_TEMP,
                PID_ACCEL_PEDAL_D,
                PID_FUEL_LEVEL,
                PID_MONITOR_STATUS,
                PID_INTAKE_MAP,
            ],
            cycle_interval_s=0.05,
        )
        source.telemetry_received.connect(received.append, Qt.ConnectionType.DirectConnection)
        source.start()

        deadline = time.time() + 2.0
        while time.time() < deadline and not any(r.speed_kmh == 72.0 and r.motor_rpm == 2000 for r in received):
            app.processEvents()
            time.sleep(0.05)

        source.stop()
        stop_event.set()
        ecu_thread.join(timeout=1.0)
        ecu_bus.shutdown()

        self.assertTrue(len(received) > 0, "Expected TelemetryRecord emissions")
        latest = received[-1]
        self.assertEqual(latest.speed_kmh, 72.0)
        self.assertEqual(latest.motor_rpm, 2000)
        self.assertEqual(latest.motor_temp_c, 88.0)
        self.assertAlmostEqual(latest.throttle_pct, 50.2, places=1)
        self.assertAlmostEqual(latest.battery_soc, 80.0, places=1)
        self.assertEqual(latest.warnings, ["CHECK_ENGINE (2 DTC)"])
        self.assertEqual(source.extra_diagnostics.get("map_kpa"), 95.0)


if __name__ == "__main__":
    unittest.main()
