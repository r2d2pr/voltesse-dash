"""
Voltesse Dash - Main Application Entrypoint
Orchestrates the PostgreSQL database logger, multi-mode telemetry streams
(CAN Bus Race Mode, Keyboard Game Simulation Mode, Autonomous Test Mode),
and the PyQt6 driver cockpit GUI.
Supports Automatic and Sequential Manual transmission switching,
as well as runtime write access controls and session export capabilities.
"""

import argparse
import atexit
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from typing import Optional

# Prevent Qt from auto-zooming or applying fractional High-DPI scaling
# on embedded touchscreens (e.g. Raspberry Pi 800x480).
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")
os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "0")
os.environ.setdefault("QT_SCALE_FACTOR", "1.0")

from PyQt6.QtCore import QSocketNotifier, Qt, QTimer
from PyQt6.QtWidgets import QApplication

from src.can_bus_source import CANTelemetrySource
from src.dashboard_gui import VoltesseDashboard
from src.database import DatabaseManager, redact_db_url
from src.obd_bus_source import OBDTelemetrySource
from src.simulation_source import SimulationTelemetryStream
from src.telemetry_source import MockTelemetryStream

# Configure structured logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] (%(name)s) %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("voltesse.main")

# Operating mode -> VEHICLE_SESSION.source_type
MODE_TO_SOURCE_TYPE = {
    "RACE": "CAN_BUS",
    "SIMULATION": "SIMULATION",
    "TEST": "TEST",
    "OBD": "OBD_II",
}


class VoltesseApp:
    """Application Controller managing lifecycle, operating modes, and signal routing."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        if hasattr(Qt, "HighDpiScaleFactorRoundingPolicy"):
            QApplication.setHighDpiScaleFactorRoundingPolicy(
                Qt.HighDpiScaleFactorRoundingPolicy.Floor
            )
        self.app = QApplication.instance() or QApplication(sys.argv)
        self.app.setApplicationName("Voltesse Dash")

        # 1. Initialize Distraction-Free Cockpit GUI Immediately (Prevents startup black screen under Cage/Wayland)
        logger.info("Initializing Cockpit GUI...")
        self.gui = VoltesseDashboard()
        if not getattr(args, "show_cursor", False):
            QApplication.setOverrideCursor(Qt.CursorShape.BlankCursor)
            self.gui.setCursor(Qt.CursorShape.BlankCursor)
        if getattr(args, "ui_scale", None) is not None:
            self.gui.set_user_scale(args.ui_scale)
        # v4.1.0: Imperial is the sole, enforced unit system
        self.gui.set_unit_system("IMPERIAL")
        if getattr(args, "view", None):
            self.gui.set_hero_view(args.view)
        if getattr(args, "swap_wings", False):
            self.gui.set_wing_swap(args.swap_wings)
        if getattr(args, "no_animation", False):
            self.gui.set_animation_enabled(False)
        if getattr(args, "theme", None):
            self.gui.set_cluster_theme(args.theme)
        if getattr(args, "palette", None):
            self.gui.set_palette(args.palette)

        # Screen enumeration & hardware detection
        screens = self.app.screens()
        for i, s in enumerate(screens):
            g = s.geometry()
            logger.info(
                "Display %d: '%s' %dx%d (offset +%d+%d, DPI: %.1f, DPR: %.2f)",
                i, s.name(), g.width(), g.height(), g.x(), g.y(),
                s.logicalDotsPerInch(), s.devicePixelRatio(),
            )

        # Select target display: CLI flag --screen or auto-detect DSI / 800x480 embedded cluster
        selected_screen = self.app.primaryScreen()
        target_scr = getattr(args, "screen", None)
        if target_scr is not None:
            for i, s in enumerate(screens):
                if target_scr == str(i) or target_scr.lower() in s.name().lower():
                    selected_screen = s
                    logger.info("Selected display '%s' via --screen %s", s.name(), target_scr)
                    break
        else:
            # Auto-detect embedded cluster display (prefer DSI or 800x480 panel over external HDMI)
            for s in screens:
                g = s.geometry()
                if "dsi" in s.name().lower() or (g.width() == 800 and g.height() == 480):
                    selected_screen = s
                    logger.info(
                        "Auto-detected embedded cluster display: '%s' (%dx%d)",
                        s.name(), g.width(), g.height()
                    )
                    break

        screen_w, screen_h = 800, 480
        dpi = 96.0
        dpr = 1.0
        geom_x, geom_y = 0, 0
        if selected_screen:
            geom = selected_screen.geometry()
            screen_w, screen_h = geom.width(), geom.height()
            geom_x, geom_y = geom.x(), geom.y()
            dpi = selected_screen.logicalDotsPerInch()
            dpr = selected_screen.devicePixelRatio()

        logger.info(
            "Active display target: '%s' %dx%d at +%d+%d (DPI: %.1f, DPR: %.2f)",
            selected_screen.name() if selected_screen else "Default",
            screen_w, screen_h, geom_x, geom_y, dpi, dpr,
        )

        # Allow user to force specific resolution via --geometry WxH (e.g. 800x480)
        forced_geom = getattr(args, "geometry", None)
        if forced_geom and "x" in forced_geom:
            try:
                gw, gh = map(int, forced_geom.lower().split("x"))
                screen_w, screen_h = gw, gh
                logger.info("Overriding geometry via --geometry: %dx%d", gw, gh)
            except ValueError:
                logger.warning("Invalid --geometry '%s', expected WxH (e.g. 800x480)", forced_geom)

        self.gui.resize(screen_w, screen_h)

        # Display GUI window immediately to map to Wayland/X11 surface without delay
        if args.windowed:
            logger.info("Launching in windowed development mode (%dx%d)...", screen_w, screen_h)
            self.gui.show()
        else:
            logger.info(
                "Launching in fullscreen cockpit mode on '%s' (%dx%d at +%d+%d)...",
                selected_screen.name() if selected_screen else "Default",
                screen_w, screen_h, geom_x, geom_y,
            )
            self.gui.setGeometry(geom_x, geom_y, screen_w, screen_h)
            self.gui.showFullScreen()

        self.app.processEvents()

        # 2. Initialize PostgreSQL Database Manager with write access controls
        db_url = getattr(args, "db_url", None)
        initial_mode = args.mode.upper() if args.mode else "RACE"
        logger.info("Initializing Database Manager...")
        read_only = getattr(args, "read_only", False)
        # v4.1.0: Database logging is continuous and always active
        write_enabled = (not read_only)

        self.db_manager = DatabaseManager(
            db_url=db_url,
            batch_size=args.batch_size,
            flush_interval_sec=args.flush_interval,
            write_enabled=write_enabled,
            read_only=read_only,
        )
        logger.info("Database target: %s", redact_db_url(self.db_manager.db_url))
        self.db_manager.set_source_type(MODE_TO_SOURCE_TYPE.get(initial_mode, "CAN_BUS"))

        # Session-based retention: keep the newest N sessions (0 disables pruning)
        self._keep_sessions = getattr(args, "keep_sessions", 20)
        if self._keep_sessions and self._keep_sessions > 0:
            self.db_manager.prune_old_sessions(keep_sessions=self._keep_sessions)

        self.driver_name = getattr(args, "driver", "Driver 1") or "Driver 1"
        self.session_id = self.db_manager.start_session(
            initial_soc=88.5, driver_identifier=self.driver_name
        )

        # Reflect database write logging state on top HUD ribbon
        self.gui.set_logging_state(
            write_enabled=self.db_manager.is_write_enabled(),
            read_only=self.db_manager.read_only,
        )

        # 3. Initialize Telemetry Sources
        logger.info("Initializing Telemetry Sources (Race CAN, Game Sim, Test Autonomous, OBD-II)...")
        # Mode 1: Default Race Mode (Pure EV CAN Bus)
        self.can_stream = CANTelemetrySource(
            interface=args.can_interface,
            channel=args.can_channel,
            enable_mock_bus=args.can_mock,
        )

        # Mode 2: Interactive Video-Game Simulation Mode
        self.sim_stream = SimulationTelemetryStream(
            update_interval_ms=args.interval_ms
        )

        # Mode 3: Test Mode (Autonomous mock telemetry stream)
        self.test_stream = MockTelemetryStream(
            update_interval_ms=args.interval_ms
        )

        # Mode 4: Standard OBD-II PID Polling Mode (live display only, no DB logging)
        self.obd_stream = OBDTelemetrySource(
            interface=args.can_interface,
            channel=args.can_channel,
        )

        self.current_mode: Optional[str] = None

        # Record each source's connection status with its readings (TELEMETRY_LOG.signal_status)
        for stream in (self.can_stream, self.sim_stream, self.test_stream, self.obd_stream):
            stream.status_changed.connect(self.db_manager.set_signal_status)

        # 4. Wire Interactive Signals from GUI
        self.gui.mode_switch_requested.connect(self.switch_mode)
        self.gui.simulation_input_changed.connect(self._handle_sim_inputs)
        self.gui.drive_mode_requested.connect(self._cycle_drive_mode)
        self.gui.gear_shift_requested.connect(self._shift_gear)
        self.gui.transmission_toggle_requested.connect(self._toggle_transmission)
        self.gui.gear_up_requested.connect(self._shift_up)
        self.gui.gear_down_requested.connect(self._shift_down)
        self.gui.logging_toggle_requested.connect(self._toggle_logging)
        self.gui.units_toggle_requested.connect(self._toggle_units)
        self.gui.pause_requested.connect(self._toggle_pause)

        # Connect window close / application quit
        self._shutdown_done = False
        self.app.aboutToQuit.connect(self.shutdown)

        # Poll for OS termination signals (SIGTERM / SIGINT / SIGHUP) + zero-latency wakeup socket
        self._signal_timer = QTimer(self.app)
        self._signal_timer.setInterval(100)
        self._signal_timer.timeout.connect(self._check_shutdown_signal)
        self._signal_timer.start()

        self._wakeup_r = None
        self._wakeup_w = None
        self._wakeup_notifier = None
        try:
            rsock, wsock = socket.socketpair()
            rsock.setblocking(False)
            wsock.setblocking(False)
            signal.set_wakeup_fd(wsock.fileno(), warn_on_full_buffer=False)
            self._wakeup_r, self._wakeup_w = rsock, wsock
            self._wakeup_notifier = QSocketNotifier(rsock.fileno(), QSocketNotifier.Type.Read, self.app)
            self._wakeup_notifier.activated.connect(self._on_wakeup_socket)
        except Exception:
            pass

        # Periodic retention pruning (every 1 hour) for multi-day continuous runs
        self._retention_timer = QTimer(self.app)
        if self._keep_sessions and self._keep_sessions > 0:
            self._retention_timer.setInterval(3600 * 1000)
            self._retention_timer.timeout.connect(self._run_periodic_retention)
            self._retention_timer.start()

        # Track statistics for session summary
        self._max_speed = 0.0
        self._speed_sum = 0.0
        self._speed_count = 0
        self._total_distance = 0.0
        self._final_soc = 88.5

        # UDP Broadcaster for real-time pit-wall stream (20 Hz)
        self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp_target = ("127.0.0.1", 9871)
        self._last_udp_broadcast = 0.0
        self._udp_interval = 0.05  # 20 Hz (50 ms)

        # UDP Command Receiver for Two-Way Pit-Wall Controls (Port 9872)
        self._cmd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._cmd_sock.bind(("127.0.0.1", 9872))
            self._cmd_sock.setblocking(False)
        except Exception as e:
            logger.warning("Could not bind UDP command socket on 127.0.0.1:9872: %s", e)

        self._cmd_timer = QTimer()
        self._cmd_timer.setInterval(50)
        self._cmd_timer.timeout.connect(self._poll_udp_commands)
        self._cmd_timer.start()

        self.pit_limiter_active = False
        self.power_limit_pct = 100.0

        # 5. Activate Default Mode (Default: RACE)
        self.switch_mode(initial_mode)

    def _broadcast_telemetry_udp(self, record) -> None:
        """Broadcasts live telemetry over local UDP loopback at 20 Hz."""
        now = time.time()
        if (now - self._last_udp_broadcast) < self._udp_interval:
            return
        self._last_udp_broadcast = now
        try:
            speed_kmh = float(getattr(record, "speed_kmh", 0.0) or 0.0)
            power_kw = float(getattr(record, "battery_power_kw", 0.0) or 0.0)
            soc = float(getattr(record, "battery_soc", 0.0) or 0.0)
            mot_c = float(getattr(record, "motor_temp_c", 0.0) or 0.0)
            inv_c = float(getattr(record, "inverter_temp_c", 0.0) or 0.0)
            bat_c = float(getattr(record, "battery_temp_c", 0.0) or 0.0)
            mot_f = round((mot_c * 9.0 / 5.0) + 32.0, 1)
            inv_f = round((inv_c * 9.0 / 5.0) + 32.0, 1)
            bat_f = round((bat_c * 9.0 / 5.0) + 32.0, 1)
            payload_dict = {
                "speed": round(speed_kmh * 0.621371, 1),
                "rpm": int(getattr(record, "motor_rpm", 0) or 0),
                "battery": round(soc, 1),
                "temperature": mot_f,
                "motor_temp_f": mot_f,
                "inverter_temp_f": inv_f,
                "battery_temp_f": bat_f,
                "power": round(power_kw * 1000.0),
                "power_kw": round(power_kw, 2),
                "voltage": round(float(getattr(record, "battery_voltage", 0.0) or 0.0), 1),
                "current": round(float(getattr(record, "battery_current", 0.0) or 0.0), 1),
                "throttle_pct": round(float(getattr(record, "throttle_pct", 0.0) or 0.0), 1),
                "brake_pct": round(float(getattr(record, "brake_pct", 0.0) or 0.0), 1),
                "gear": getattr(record, "gear", "D") or "D",
                "transmission_mode": getattr(record, "transmission_mode", "AUTO") or "AUTO",
                "drive_mode": getattr(record, "drive_mode", "DRIVE") or "DRIVE",
                "est_range_mi": int(round(soc * 2.6)),
                "pit_limiter": getattr(self, "pit_limiter_active", False),
                "power_limit_pct": getattr(self, "power_limit_pct", 100.0),
                "warnings": list(getattr(record, "warnings", []) or []),
                "driver": getattr(self, "driver_name", "Driver 1"),
                "timestamp": now,
                "mode": self.current_mode,
            }
            if self.current_mode == "OBD" and self.obd_stream.extra_diagnostics:
                payload_dict["obd_extra"] = dict(self.obd_stream.extra_diagnostics)
            payload = json.dumps(payload_dict).encode("utf-8")
            self._udp_sock.sendto(payload, self._udp_target)
        except Exception:
            pass  # Non-blocking fire-and-forget; never stall vehicle GUI

    def _poll_udp_commands(self) -> None:
        """Polls incoming pit-wall vehicle commands over UDP loopback."""
        if not hasattr(self, "_cmd_sock"):
            return
        try:
            while True:
                data, _ = self._cmd_sock.recvfrom(4096)
                if not data:
                    break
                cmd = json.loads(data.decode("utf-8"))
                self._handle_pitwall_command(cmd)
        except (BlockingIOError, socket.error):
            pass
        except Exception as e:
            logger.debug("Error processing UDP command: %s", e)

    def _handle_pitwall_command(self, cmd: dict) -> None:
        action = cmd.get("action")
        logger.info("Received pit-wall vehicle command: %s", cmd)

        stream = self._stream_for_mode(self.current_mode)

        if action == "SET_DRIVE_MODE":
            mode = cmd.get("value")
            if mode in ("ECO", "DRIVE", "SPORT"):
                if stream and hasattr(stream, "drive_mode"):
                    stream.drive_mode = mode
                if hasattr(self.gui, "mode_badge"):
                    self.gui.mode_badge.setText(mode)

        elif action == "SET_PIT_LIMIT":
            self.pit_limiter_active = bool(cmd.get("enabled", False))
            if hasattr(self.gui, "status_badge"):
                if self.pit_limiter_active:
                    self.gui.status_badge.setText("⚠️ PIT SPEED LIMITER (35 MPH)")
                    self.gui.status_badge.setStyleSheet(
                        "background-color: rgba(255, 184, 0, 0.25); color: #FFD166; padding: 2px 10px; border-radius: 4px; border: 1px solid #FFB800; font-weight: bold;"
                    )
                    self.gui.status_badge.setVisible(True)
                elif not (stream and getattr(stream, "warnings", [])):
                    self.gui.status_badge.setVisible(False)

        elif action == "SET_POWER_LIMIT":
            self.power_limit_pct = float(cmd.get("value", 100.0))

        elif action == "INJECT_DTC":
            code = cmd.get("code", "P0A38")
            desc = cmd.get("desc", "FAULT")
            dtc_str = f"{code}: {desc}"
            if stream and hasattr(stream, "warnings"):
                if dtc_str not in stream.warnings:
                    stream.warnings.append(dtc_str)
                    if hasattr(self.gui, "speed_gauge") and hasattr(self.gui.speed_gauge, "show_dtc_toast"):
                        self.gui.speed_gauge.show_dtc_toast(dtc_str)

        elif action == "CLEAR_DTC":
            if stream and hasattr(stream, "warnings"):
                stream.warnings.clear()
            if hasattr(self.gui, "status_badge") and not self.pit_limiter_active:
                self.gui.status_badge.setVisible(False)
            if hasattr(self.gui, "_known_warnings"):
                self.gui._known_warnings.clear()

        elif action == "SET_DRIVER_NAME":
            name = str(cmd.get("value") or cmd.get("name") or "").strip()
            if name:
                self.driver_name = name
                if hasattr(self, "db_manager") and self.db_manager:
                    self.db_manager.update_driver_identifier(name)
                logger.info("Updated driver name to '%s' via pitwall command", name)

    def _stream_for_mode(self, mode: Optional[str]):
        """Returns the telemetry stream object for the given operating mode."""
        return {
            "RACE": self.can_stream,
            "SIMULATION": self.sim_stream,
            "TEST": self.test_stream,
            "OBD": self.obd_stream,
        }.get(mode or "")

    def switch_mode(self, mode: str) -> None:
        """
        Dynamically transitions between telemetry modes:
        - RACE: Pure EV CAN Bus
        - SIMULATION: Interactive video game controls
        - TEST: Autonomous mock stream
        - OBD: Standard OBD-II PID polling (live display only, no DB logging)
        """
        if mode == self.current_mode:
            return

        logger.info("Switching operating mode to: %s", mode)
        if mode != "OBD":
            self.db_manager.set_source_type(MODE_TO_SOURCE_TYPE.get(mode, "CAN_BUS"))

        prev_stream = self._stream_for_mode(self.current_mode)
        if prev_stream is not None:
            for slot in (
                self.gui.update_telemetry,
                self.db_manager.log_telemetry,
                self._track_stats,
                self._broadcast_telemetry_udp,
            ):
                try:
                    prev_stream.telemetry_received.disconnect(slot)
                except Exception:
                    pass
            if prev_stream.isRunning():
                prev_stream.stop()

        self.current_mode = mode
        next_stream = self._stream_for_mode(mode)
        if next_stream is not None:
            next_stream.telemetry_received.connect(self.gui.update_telemetry)
            if mode != "OBD":
                next_stream.telemetry_received.connect(self.db_manager.log_telemetry)
            next_stream.telemetry_received.connect(self._track_stats)
            next_stream.telemetry_received.connect(self._broadcast_telemetry_udp)
            if not next_stream.isRunning():
                next_stream.start()

        # Inform GUI of operating mode change
        self.gui.set_operating_mode(mode)

    def _handle_sim_inputs(self, throttle: bool, brake: bool, steer_l: bool, steer_r: bool) -> None:
        """Dispatches active driving controls to simulation stream."""
        if self.current_mode == "SIMULATION":
            self.sim_stream.set_inputs(
                throttle=throttle,
                brake=brake,
                steer_left=steer_l,
                steer_right=steer_r,
            )

    def _cycle_drive_mode(self) -> None:
        """Cycles vehicle drive modes (ECO -> DRIVE -> SPORT)."""
        stream = self._stream_for_mode(self.current_mode)
        if stream is not None:
            new_mode = stream.cycle_drive_mode()
            logger.info("%s drive mode set to: %s", self.current_mode, new_mode)

    def _toggle_transmission(self) -> None:
        """Toggles between AUTO and MANUAL transmission (restricted in TEST mode)."""
        if self.current_mode == "TEST":
            logger.warning("Transmission toggle rejected: TEST mode is restricted to AUTO.")
            return
        stream = self._stream_for_mode(self.current_mode)
        if stream is not None:
            new_mode = stream.toggle_transmission_mode()
            logger.info("%s transmission mode toggled to: %s", self.current_mode, new_mode)

    def _shift_up(self) -> None:
        """Shifts up sequentially in manual mode, or advances selector in auto mode."""
        stream = self._stream_for_mode(self.current_mode)
        if stream is not None:
            new_gear = stream.shift_up()
            logger.info("%s shifted up to: %s", self.current_mode, new_gear)

    def _shift_down(self) -> None:
        """Shifts down sequentially in manual mode, or reverses selector in auto mode."""
        stream = self._stream_for_mode(self.current_mode)
        if stream is not None:
            new_gear = stream.shift_down()
            logger.info("%s shifted down to: %s", self.current_mode, new_gear)

    def _shift_gear(self) -> None:
        """Cycles gears forward (G key)."""
        stream = self._stream_for_mode(self.current_mode)
        if stream is not None:
            new_gear = stream.shift_gear()
            logger.info("%s gear shifted to: %s", self.current_mode, new_gear)

    def _toggle_units(self) -> None:
        """Logs runtime toggle of units."""
        logger.info("Cockpit unit system switched to: %s", self.gui.unit_system)

    def _toggle_logging(self) -> None:
        """Database telemetry logging is continuous and always active in v4.1.0."""
        if self.db_manager.read_only:
            self.gui.status_badge.setText("⚠️ DATABASE IN READ-ONLY MODE")
            self.gui.status_badge.setStyleSheet(
                "background-color: rgba(255, 184, 0, 0.25); color: #FFB800; padding: 2px 8px; border-radius: 4px; font-weight: bold;"
            )
            self.gui.status_badge.setVisible(True)
            return

        self.db_manager.set_write_access(True)
        self.gui.set_logging_state(True, False)
        if self.db_manager._current_session_id is None:
            self.session_id = self.db_manager.start_session(
                initial_soc=self._final_soc, driver_identifier=self.driver_name
            )
        self.gui.status_badge.setText("DATABASE LOGGING ALWAYS ACTIVE")
        self.gui.status_badge.setStyleSheet(
            "background-color: rgba(0, 245, 160, 0.20); color: #00F5A0; padding: 2px 8px; border-radius: 4px; font-weight: bold;"
        )
        self.gui.status_badge.setVisible(True)

    def _toggle_pause(self) -> None:
        """Pauses or resumes the active stream (Space key)."""
        stream = self._stream_for_mode(self.current_mode)
        if stream is not None:
            p = stream.toggle_pause()
            logger.info("%s stream paused: %s", self.current_mode, p)

    def _track_stats(self, record) -> None:
        if record.speed_kmh > self._max_speed:
            self._max_speed = record.speed_kmh
        self._speed_sum += record.speed_kmh
        self._speed_count += 1
        self._total_distance = record.trip_distance_km
        self._final_soc = record.battery_soc
        if self.current_mode == "OBD" and hasattr(self.gui, "update_obd_diagnostics"):
            self.gui.update_obd_diagnostics(self.obd_stream.extra_diagnostics)

    def _on_wakeup_socket(self) -> None:
        if self._wakeup_r is not None:
            try:
                self._wakeup_r.recv(64)
            except Exception:
                pass
        self._check_shutdown_signal()

    def _check_shutdown_signal(self) -> None:
        if _shutdown_requested:
            logger.info("OS termination signal received; quitting Qt event loop.")
            self.app.quit()

    def _run_periodic_retention(self) -> None:
        if not self._keep_sessions or self._keep_sessions <= 0 or self.db_manager.read_only:
            return
        threading.Thread(
            target=self.db_manager.prune_old_sessions,
            kwargs={"keep_sessions": self._keep_sessions},
            name="VoltesseRetention",
            daemon=True,
        ).start()

    def start(self) -> int:
        """Enters Qt event loop."""
        logger.info("Voltesse Dash started successfully in %s mode.", self.current_mode)
        return self.app.exec()

    def shutdown(self) -> None:
        """Clean shutdown handler ensuring threads and DB connections flush."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._signal_timer.stop()
        self._retention_timer.stop()
        if self._wakeup_notifier is not None:
            self._wakeup_notifier.setEnabled(False)
        try:
            signal.set_wakeup_fd(-1)
        except Exception:
            pass
        for wsock_attr in ("_wakeup_r", "_wakeup_w"):
            try:
                sock = getattr(self, wsock_attr, None)
                if sock is not None:
                    sock.close()
            except Exception:
                pass
        logger.info("Shutting down Voltesse Dash...")

        for stream in (self.can_stream, self.sim_stream, self.test_stream, self.obd_stream):
            if stream.isRunning():
                stream.stop()

        avg_speed = (self._speed_sum / self._speed_count) if self._speed_count else 0.0

        # Complete trip session in database
        self.db_manager.end_session(
            final_soc=self._final_soc,
            max_speed=self._max_speed,
            avg_speed=avg_speed,
            distance_km=self._total_distance,
            energy_kwh=0.0,
        )

        # Flush batched writes and close database
        self.db_manager.close()

        # Close UDP sockets
        for sock_attr in ("_udp_sock", "_cmd_sock"):
            try:
                sock = getattr(self, sock_attr, None)
                if sock is not None:
                    sock.close()
            except Exception:
                pass

        logger.info("Shutdown complete.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Voltesse Dash Embedded Telemetry Cockpit")
    parser.add_argument(
        "--mode",
        type=str,
        default="RACE",
        choices=["RACE", "SIMULATION", "TEST", "OBD"],
        help="Initial telemetry operating mode (default: RACE - CAN Bus)",
    )
    parser.add_argument(
        "--can-interface",
        type=str,
        default=None,
        help="CAN interface driver (e.g. socketcan, virtual, pcan)",
    )
    parser.add_argument(
        "--can-channel",
        type=str,
        default=None,
        help="CAN channel name (e.g. can0, vcan0)",
    )
    parser.add_argument(
        "--can-mock",
        action="store_true",
        help="Enable mock CAN transmitter for bench testing without live vehicle ECU",
    )
    parser.add_argument(
        "--db-url",
        type=str,
        default=None,
        help=(
            "PostgreSQL connection URL, e.g. postgresql://user:password@host:5432/voltesse_dash "
            "(default: $VOLTESSE_DB_URL, else postgresql://voltesse@localhost:5432/voltesse_dash)"
        ),
    )
    parser.add_argument(
        "--keep-sessions",
        type=int,
        default=20,
        help="Keep only the newest N vehicle sessions at startup (default: 20, 0 = keep everything)",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Open the database in strict read-only mode (disables session and telemetry writes)",
    )
    parser.add_argument(
        "--no-logging",
        action="store_true",
        help="Launch with telemetry database logging disabled initially (toggleable via key L)",
    )
    parser.add_argument(
        "--export-csv",
        type=int,
        metavar="SESSION_ID",
        default=None,
        help="Export a specific vehicle session to CSV and exit",
    )
    parser.add_argument(
        "--export-json",
        type=int,
        metavar="SESSION_ID",
        default=None,
        help="Export a specific vehicle session to JSON and exit",
    )
    parser.add_argument(
        "--export-summary",
        action="store_true",
        help="Export summary of all vehicle sessions to CSV and exit",
    )
    parser.add_argument(
        "--interval-ms",
        type=int,
        default=50,
        help="Telemetry poll interval in milliseconds (default: 50ms = 20Hz)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=25,
        help="Number of records to batch before committing to PostgreSQL",
    )
    parser.add_argument(
        "--flush-interval",
        type=float,
        default=1.0,
        help="Max time in seconds between database batch commits",
    )
    parser.add_argument(
        "--windowed",
        action="store_true",
        help="Launch in windowed mode rather than fullscreen (default: fullscreen)",
    )
    parser.add_argument(
        "--geometry",
        type=str,
        default=None,
        help="Explicit window resolution WxH (e.g. 800x480 for Raspberry Pi displays)",
    )
    parser.add_argument(
        "--screen",
        type=str,
        default=None,
        help="Target display name or index (e.g. DSI-1, HDMI-A-1, 0, 1; default: auto-prefer DSI/800x480)",
    )
    parser.add_argument(
        "--scale",
        "--ui-scale",
        dest="ui_scale",
        type=float,
        default=None,
        help="Custom cockpit UI scaling factor (e.g. 0.85 for compact/Raspberry Pi screens, default: auto)",
    )
    parser.add_argument(
        "--imperial",
        action="store_true",
        default=True,
        help="Cockpit is permanently configured in Imperial units (mph, mi, °F, psi, lb-ft)",
    )
    parser.add_argument(
        "--units",
        type=str,
        default="imperial",
        choices=["imperial", "metric"],
        help="Initial unit system (default: imperial)",
    )
    parser.add_argument(
        "--show-cursor",
        action="store_true",
        help="Keep mouse cursor visible (default: hidden for distraction-free cockpit)",
    )
    parser.add_argument(
        "--view",
        type=str,
        default="speed",
        choices=["speed", "battery", "powertrain", "tpms"],
        help="Initial page view for central cluster (speed, battery, powertrain, tpms; default: speed)",
    )
    parser.add_argument(
        "--swap-wings",
        action="store_true",
        help="Swap left and right cockpit wings (default: false)",
    )
    parser.add_argument(
        "--no-animation",
        action="store_true",
        help="Disable slide animations when switching cockpit views",
    )
    parser.add_argument(
        "--theme",
        type=str,
        default="oled",
        choices=["oled", "classic"],
        help="Cockpit display visual theme (oled [beta full black mint] or classic; default: oled)",
    )
    parser.add_argument(
        "--palette",
        type=str,
        default="mint",
        choices=["mint", "stealth", "amber", "redline", "synthwave"],
        help="Initial ambient accent palette in OLED mode (mint, stealth, amber, redline, synthwave; default: mint)",
    )
    parser.add_argument(
        "--driver",
        type=str,
        default="Driver 1",
        help="Active driver identifier / name for session recording (default: Driver 1)",
    )
    return parser.parse_args()


_shutdown_requested = False


def _request_shutdown(signum, _frame) -> None:
    global _shutdown_requested
    _shutdown_requested = True


def main() -> None:
    # Handle Ctrl+C, systemd SIGTERM, and SIGHUP cleanly so sessions close as COMPLETED
    signal.signal(signal.SIGINT, _request_shutdown)
    signal.signal(signal.SIGTERM, _request_shutdown)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _request_shutdown)

    args = parse_args()

    # Handle direct database export commands if requested
    if args.export_csv is not None or args.export_json is not None or args.export_summary:
        db = DatabaseManager(db_url=args.db_url, read_only=True)
        try:
            if args.export_csv is not None:
                path = db.export_session_to_csv(args.export_csv)
                print(f"Exported session {args.export_csv} to CSV: {path}")
            if args.export_json is not None:
                path = db.export_session_to_json(args.export_json)
                print(f"Exported session {args.export_json} to JSON: {path}")
            if args.export_summary:
                path = db.export_all_sessions_summary_csv()
                print(f"Exported all sessions summary to CSV: {path}")
        except Exception as e:
            print(f"Export failed: {e}")
            sys.exit(1)
        finally:
            db.close()
        sys.exit(0)

    voltesse_app = VoltesseApp(args)
    atexit.register(voltesse_app.shutdown)
    sys.exit(voltesse_app.start())


if __name__ == "__main__":
    main()
