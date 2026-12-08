"""
Voltesse Dash - Standard OBD-II (SAE J1979) CAN Telemetry Source
Uses native C SocketCAN poller (native/obd_poller) when available for ~25-30 Hz
priority-tiered polling, with python-can priority-tiered fallback for Windows/virtual tests.
"""

import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from src.can_bus_source import CANTelemetrySource
from src.database import TelemetryRecord

try:
    import can
except ImportError:
    can = None

logger = logging.getLogger("voltesse.obd_bus")

OBD_REQUEST_ID = 0x7DF
OBD_RESPONSE_MIN = 0x7E8
OBD_RESPONSE_MAX = 0x7EF

# Standard Mode 01 PIDs supported by 2014 Dodge Durango (ECM 0x7E8 / TCM 0x7E9)
PID_MONITOR_STATUS = 0x01
PID_ENGINE_LOAD = 0x04
PID_COOLANT_TEMP = 0x05
PID_INTAKE_MAP = 0x0B
PID_ENGINE_RPM = 0x0C
PID_VEHICLE_SPEED = 0x0D
PID_TIMING_ADVANCE = 0x0E
PID_INTAKE_AIR_TEMP = 0x0F
PID_THROTTLE_POS = 0x11
PID_RUN_TIME = 0x1F
PID_FUEL_LEVEL = 0x2F
PID_BAROMETRIC_PRESSURE = 0x33
PID_CATALYST_TEMP_B1S1 = 0x3C
PID_CATALYST_TEMP_B2S1 = 0x3D
PID_CTRL_MOD_VOLTAGE = 0x42
PID_ABS_LOAD = 0x43
PID_AMBIENT_AIR_TEMP = 0x46
PID_ACCEL_PEDAL_D = 0x49
PID_ETHANOL_PCT = 0x52

FAST_POLL_PIDS: List[int] = [
    PID_ENGINE_RPM,
    PID_VEHICLE_SPEED,
    PID_ACCEL_PEDAL_D,
    PID_ENGINE_LOAD,
]

SLOW_POLL_PIDS: List[int] = [
    PID_THROTTLE_POS,
    PID_COOLANT_TEMP,
    PID_INTAKE_AIR_TEMP,
    PID_AMBIENT_AIR_TEMP,
    PID_FUEL_LEVEL,
    PID_CTRL_MOD_VOLTAGE,
    PID_MONITOR_STATUS,
    PID_INTAKE_MAP,
    PID_TIMING_ADVANCE,
    PID_RUN_TIME,
    PID_BAROMETRIC_PRESSURE,
    PID_CATALYST_TEMP_B1S1,
    PID_CATALYST_TEMP_B2S1,
    PID_ABS_LOAD,
    PID_ETHANOL_PCT,
]

DEFAULT_POLL_PIDS: List[int] = FAST_POLL_PIDS + SLOW_POLL_PIDS
NATIVE_POLLER_PATH = Path(__file__).resolve().parent.parent / "native" / "obd_poller"


def decode_obd_pid(can_id: int, data: bytes) -> Optional[Tuple[int, float]]:
    """
    Decodes a single-frame ISO 15765-2 OBD-II Mode 01 response.
    Returns (pid, decoded_value) or None if the frame is not a valid Mode 01 reply.
    """
    if not (OBD_RESPONSE_MIN <= can_id <= OBD_RESPONSE_MAX):
        return None
    if len(data) < 4 or data[1] != 0x41:
        return None

    pid = data[2]
    a = data[3]
    b = data[4] if len(data) >= 5 else 0

    if pid == PID_MONITOR_STATUS:
        return (pid, float(a))
    if pid in (PID_ENGINE_LOAD, PID_THROTTLE_POS, PID_FUEL_LEVEL, PID_ACCEL_PEDAL_D, PID_ETHANOL_PCT):
        return (pid, (a * 100.0) / 255.0)
    if pid in (PID_COOLANT_TEMP, PID_INTAKE_AIR_TEMP, PID_AMBIENT_AIR_TEMP):
        return (pid, float(a - 40))
    if pid in (PID_INTAKE_MAP, PID_VEHICLE_SPEED, PID_BAROMETRIC_PRESSURE):
        return (pid, float(a))
    if pid == PID_ENGINE_RPM:
        if len(data) < 5:
            return None
        return (pid, ((a << 8) | b) / 4.0)
    if pid == PID_TIMING_ADVANCE:
        return (pid, (a / 2.0) - 64.0)
    if pid == PID_RUN_TIME:
        if len(data) < 5:
            return None
        return (pid, float((a << 8) | b))
    if pid in (PID_CATALYST_TEMP_B1S1, PID_CATALYST_TEMP_B2S1):
        if len(data) < 5:
            return None
        return (pid, (((a << 8) | b) / 10.0) - 40.0)
    if pid == PID_CTRL_MOD_VOLTAGE:
        if len(data) < 5:
            return None
        return (pid, ((a << 8) | b) / 1000.0)
    if pid == PID_ABS_LOAD:
        if len(data) < 5:
            return None
        return (pid, (((a << 8) | b) * 100.0) / 255.0)

    return None


class OBDTelemetrySource(CANTelemetrySource):
    """
    QThread polling standard OBD-II Mode 01 PIDs over CAN (0x7DF -> 0x7E8..0x7EF)
    and emitting TelemetryRecord snapshots for the Voltesse Dash cockpit.
    """

    def __init__(
        self,
        interface: Optional[str] = None,
        channel: Optional[str] = None,
        bitrate: int = 500000,
        poll_pids: Optional[List[int]] = None,
        cycle_interval_s: float = 0.035,
        parent=None,
    ):
        super().__init__(
            interface=interface,
            channel=channel,
            bitrate=bitrate,
            enable_mock_bus=False,
            dbc_path=None,
            parent=parent,
        )
        self.custom_poll_pids = list(poll_pids) if poll_pids is not None else None
        self.cycle_interval_s = max(0.015, cycle_interval_s)
        self.battery_soc = 100.0
        self.battery_voltage = 12.6
        self.battery_temp_c = 22.0
        self.motor_temp_c = 25.0
        self.inverter_temp_c = 25.0
        self._engine_load_pct = 0.0
        self._has_pedal_pos = False
        self.extra_diagnostics: Dict[str, float] = {}
        self._native_proc: Optional[subprocess.Popen] = None

    def _apply_pid(self, pid: int, value: float) -> None:
        """Maps a decoded OBD-II PID value into TelemetryRecord state and extra diagnostics."""
        if pid == PID_VEHICLE_SPEED:
            self.speed_kmh = max(0.0, value)
        elif pid == PID_ENGINE_RPM:
            self.motor_rpm = max(0, int(round(value)))
        elif pid == PID_ACCEL_PEDAL_D:
            self._has_pedal_pos = True
            self.throttle_pct = min(100.0, max(0.0, value))
        elif pid == PID_THROTTLE_POS and not self._has_pedal_pos:
            self.throttle_pct = min(100.0, max(0.0, value))
        elif pid == PID_COOLANT_TEMP:
            self.motor_temp_c = value
        elif pid == PID_INTAKE_AIR_TEMP:
            self.inverter_temp_c = value
        elif pid == PID_AMBIENT_AIR_TEMP:
            self.battery_temp_c = value
        elif pid == PID_FUEL_LEVEL:
            self.battery_soc = min(100.0, max(0.0, value))
        elif pid == PID_ENGINE_LOAD:
            self._engine_load_pct = min(100.0, max(0.0, value))
            self.battery_power_kw = round((self._engine_load_pct / 100.0) * 120.0, 2)
        elif pid == PID_CTRL_MOD_VOLTAGE:
            self.battery_voltage = round(value, 2)
        elif pid == PID_MONITOR_STATUS:
            status_byte = int(value)
            mil_on = bool(status_byte & 0x80)
            dtc_count = status_byte & 0x7F
            self.warnings = [f"CHECK_ENGINE ({dtc_count} DTC)"] if (mil_on or dtc_count > 0) else []
        elif pid == PID_INTAKE_MAP:
            self.extra_diagnostics["map_kpa"] = round(value, 1)
        elif pid == PID_TIMING_ADVANCE:
            self.extra_diagnostics["timing_advance_deg"] = round(value, 1)
        elif pid == PID_RUN_TIME:
            self.extra_diagnostics["engine_run_time_s"] = int(value)
        elif pid == PID_BAROMETRIC_PRESSURE:
            self.extra_diagnostics["baro_kpa"] = round(value, 1)
        elif pid == PID_CATALYST_TEMP_B1S1:
            self.extra_diagnostics["catalyst_b1_c"] = round(value, 1)
        elif pid == PID_CATALYST_TEMP_B2S1:
            self.extra_diagnostics["catalyst_b2_c"] = round(value, 1)
        elif pid == PID_ABS_LOAD:
            self.extra_diagnostics["abs_load_pct"] = round(value, 1)
        elif pid == PID_ETHANOL_PCT:
            self.extra_diagnostics["ethanol_pct"] = round(value, 1)

    def _emit_snapshot(self, dt: float) -> None:
        self.trip_distance_km += (self.speed_kmh / 3600.0) * dt
        if self.transmission_mode == "AUTO" and self.current_gear.startswith("D"):
            self.current_gear = f"D{self.get_auto_gear_for_speed(self.speed_kmh)}"
        if not self._paused:
            record = TelemetryRecord(
                timestamp=time.time(),
                speed_kmh=self.speed_kmh,
                motor_rpm=self.motor_rpm,
                battery_soc=self.battery_soc,
                battery_voltage=self.battery_voltage,
                battery_current=0.0,
                battery_power_kw=self.battery_power_kw,
                battery_temp_c=self.battery_temp_c,
                motor_temp_c=self.motor_temp_c,
                inverter_temp_c=self.inverter_temp_c,
                throttle_pct=self.throttle_pct,
                brake_pct=self.brake_pct,
                drive_mode=self.drive_mode,
                trip_distance_km=self.trip_distance_km,
                warnings=list(self.warnings),
                steering_angle=self.steering_angle,
                gear=self.current_gear,
                transmission_mode=self.transmission_mode,
            )
            self.telemetry_received.emit(record)

    def _can_use_native_poller(self) -> bool:
        return (
            sys.platform.startswith("linux")
            and self.custom_poll_pids is None
            and (self.interface is None or self.interface == "socketcan")
            and NATIVE_POLLER_PATH.exists()
        )

    def _run_native_poller(self) -> None:
        ch = self.channel or "can0"
        logger.info("Starting native C OBD poller on %s: %s", ch, NATIVE_POLLER_PATH)
        self.status_changed.emit("CONNECTING")
        try:
            self._native_proc = subprocess.Popen(
                [str(NATIVE_POLLER_PATH), ch],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except Exception as e:
            logger.error("Failed to launch native OBD poller: %s", e)
            self.status_changed.emit("ERROR")
            return

        def _drain_stderr(pipe) -> None:
            try:
                for err_line in pipe:
                    err_line = err_line.strip()
                    if err_line:
                        logger.warning("native obd_poller: %s", err_line)
            except Exception:
                pass

        if self._native_proc.stderr is not None:
            threading.Thread(
                target=_drain_stderr,
                args=(self._native_proc.stderr,),
                name="OBDStderrDrain",
                daemon=True,
            ).start()

        connected_emitted = False
        last_emit_time = time.monotonic()

        try:
            assert self._native_proc.stdout is not None
            for line in self._native_proc.stdout:
                if not self._running:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue

                is_conn = bool(data.get("connected", False))
                if is_conn and not connected_emitted:
                    self.status_changed.emit("CONNECTED")
                    connected_emitted = True
                elif not is_conn and connected_emitted:
                    self.status_changed.emit("STALE")
                    connected_emitted = False

                self.speed_kmh = max(0.0, float(data.get("speed_kmh", 0.0)))
                self.motor_rpm = max(0, int(data.get("rpm", 0)))
                self.throttle_pct = min(100.0, max(0.0, float(data.get("throttle_pct", 0.0))))
                load_pct = min(100.0, max(0.0, float(data.get("load_pct", 0.0))))
                self.battery_power_kw = round((load_pct / 100.0) * 120.0, 2)
                self.motor_temp_c = float(data.get("coolant_c", 25.0))
                self.inverter_temp_c = float(data.get("intake_c", 25.0))
                self.battery_temp_c = float(data.get("ambient_c", 22.0))
                self.battery_soc = min(100.0, max(0.0, float(data.get("fuel_pct", 100.0))))
                self.battery_voltage = round(float(data.get("voltage", 12.6)), 2)

                mil = int(data.get("mil", 0))
                dtc_count = int(data.get("dtc_count", 0))
                self.warnings = [f"CHECK_ENGINE ({dtc_count} DTC)"] if (mil or dtc_count > 0) else []

                self.extra_diagnostics.update({
                    "map_kpa": float(data.get("map_kpa", 0.0)),
                    "timing_advance_deg": float(data.get("timing_deg", 0.0)),
                    "engine_run_time_s": int(data.get("run_time_s", 0)),
                    "baro_kpa": float(data.get("baro_kpa", 0.0)),
                    "catalyst_b1_c": float(data.get("cat_b1_c", 0.0)),
                    "catalyst_b2_c": float(data.get("cat_b2_c", 0.0)),
                    "abs_load_pct": float(data.get("abs_load_pct", 0.0)),
                    "ethanol_pct": float(data.get("ethanol_pct", 0.0)),
                })

                now = time.monotonic()
                dt = max(0.0, now - last_emit_time)
                last_emit_time = now
                self._emit_snapshot(dt)
        finally:
            if self._native_proc is not None:
                try:
                    self._native_proc.terminate()
                    self._native_proc.wait(timeout=1.5)
                except Exception:
                    try:
                        self._native_proc.kill()
                    except Exception:
                        pass
                self._native_proc = None

    def _poll_single_pid(self, pid: int, timeout_s: float = 0.012) -> bool:
        """Sends a Mode 01 request for `pid` and processes any matching responses."""
        if can is None or self._bus is None:
            return False

        req = can.Message(
            arbitration_id=OBD_REQUEST_ID,
            data=[0x02, 0x01, pid, 0x00, 0x00, 0x00, 0x00, 0x00],
            is_extended_id=False,
        )
        try:
            self._bus.send(req)
        except Exception as e:
            logger.debug("OBD send failed for PID 0x%02X: %s", pid, e)
            return False

        got_reply = False
        deadline = time.monotonic() + timeout_s
        while self._running:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                msg = self._bus.recv(timeout=remaining)
            except Exception:
                break
            if msg is None:
                break
            decoded = decode_obd_pid(msg.arbitration_id, bytes(msg.data))
            if decoded is not None:
                resp_pid, val = decoded
                self._apply_pid(resp_pid, val)
                if resp_pid == pid:
                    got_reply = True
                    break
        return got_reply

    def run(self) -> None:
        self._running = True
        try:
            if self._can_use_native_poller():
                self._run_native_poller()
                return

            if not self._init_bus() or self._bus is None:
                self.status_changed.emit("ERROR")
                return

            self.status_changed.emit("CONNECTING")
            last_reply_time = 0.0
            last_emit_time = time.monotonic()
            connected_emitted = False
            slow_idx = 0

            while self._running:
                cycle_start = time.monotonic()
                any_reply = False

                if self.custom_poll_pids is not None:
                    for pid in self.custom_poll_pids:
                        if not self._running:
                            break
                        if self._poll_single_pid(pid):
                            any_reply = True
                else:
                    for pid in FAST_POLL_PIDS:
                        if not self._running:
                            break
                        if self._poll_single_pid(pid):
                            any_reply = True
                    if self._running and SLOW_POLL_PIDS:
                        if self._poll_single_pid(SLOW_POLL_PIDS[slow_idx]):
                            any_reply = True
                        slow_idx = (slow_idx + 1) % len(SLOW_POLL_PIDS)

                now = time.monotonic()
                if any_reply:
                    last_reply_time = now
                    if not connected_emitted:
                        self.status_changed.emit("CONNECTED")
                        connected_emitted = True
                elif connected_emitted and (now - last_reply_time) > 2.0:
                    self.status_changed.emit("STALE")
                    connected_emitted = False

                dt = max(0.0, now - last_emit_time)
                last_emit_time = now
                self._emit_snapshot(dt)

                elapsed = time.monotonic() - cycle_start
                sleep_time = self.cycle_interval_s - elapsed
                if sleep_time > 0:
                    time.sleep(sleep_time)
        finally:
            if self._bus is not None:
                try:
                    self._bus.shutdown()
                except Exception:
                    pass
                self._bus = None
            self.status_changed.emit("DISCONNECTED")
            self._running = False

    def stop(self) -> None:
        self._running = False
        if self._native_proc is not None:
            try:
                self._native_proc.terminate()
            except Exception:
                pass
        super().stop()
