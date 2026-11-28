"""
Voltesse Dash - Dedicated OBD-II Live Diagnostics Page (F4 Mode)
Displays ICE/OBD-II specific telemetry (Fuel, Coolant, Temps, 14V, MAP, Timing, Catalyst, DTCs)
in an 800x480-friendly OLED grid without altering EV-mode pages.
"""

from typing import Dict, List

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QFrame, QGridLayout, QLabel, QVBoxLayout, QWidget


class _OBDCard(QFrame):
    """Compact metric card for OBD-II diagnostics."""

    def __init__(self, title: str, accent: str = "#FFB800", parent=None):
        super().__init__(parent)
        self.setStyleSheet(
            f"QFrame {{ background-color: rgba(14, 18, 24, 0.92); "
            f"border: 1px solid rgba(255, 184, 0, 0.28); border-radius: 8px; }}"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(2)

        self.title_lbl = QLabel(title)
        self.title_lbl.setStyleSheet(f"color: {accent}; font-size: 9pt; font-weight: bold; border: none; background: transparent;")
        self.value_lbl = QLabel("--")
        self.value_lbl.setStyleSheet("color: #F4F7FA; font-size: 16pt; font-weight: bold; border: none; background: transparent;")
        self.sub_lbl = QLabel("")
        self.sub_lbl.setStyleSheet("color: #8EA0B2; font-size: 8pt; border: none; background: transparent;")

        layout.addWidget(self.title_lbl)
        layout.addWidget(self.value_lbl)
        layout.addWidget(self.sub_lbl)


class OBDDiagnosticsPage(QWidget):
    """6-card live OBD-II diagnostic grid paired with CompactSpeedPod in F4 mode."""

    def __init__(self, parent=None):
        super().__init__(parent)
        grid = QGridLayout(self)
        grid.setContentsMargins(4, 4, 4, 4)
        grid.setSpacing(8)

        self.fuel_card = _OBDCard("FUEL TANK", "#00F5A0")
        self.temps_card = _OBDCard("THERMALS", "#00E5FF")
        self.volt_dtc_card = _OBDCard("14V & CHECK ENGINE", "#FFB800")
        self.air_load_card = _OBDCard("ENGINE LOAD & MAP", "#00F5A0")
        self.ign_cat_card = _OBDCard("TIMING & CATALYST", "#FFB800")
        self.run_card = _OBDCard("PEDAL & RUNTIME", "#5CFFC7")

        grid.addWidget(self.fuel_card, 0, 0)
        grid.addWidget(self.temps_card, 0, 1)
        grid.addWidget(self.volt_dtc_card, 0, 2)
        grid.addWidget(self.air_load_card, 1, 0)
        grid.addWidget(self.ign_cat_card, 1, 1)
        grid.addWidget(self.run_card, 1, 2)

    @staticmethod
    def _c_to_f(c: float) -> float:
        return (c * 9.0 / 5.0) + 32.0

    def update_from_record(self, record, extra: Dict[str, float]) -> None:
        self.fuel_card.value_lbl.setText(f"{record.battery_soc:.0f}%")
        eth = extra.get("ethanol_pct", 0.0)
        self.fuel_card.sub_lbl.setText(f"ETHANOL {eth:.0f}%" if eth > 0 else "OBD PID 0x2F")

        cool_f = self._c_to_f(record.motor_temp_c)
        iat_f = self._c_to_f(record.inverter_temp_c)
        amb_f = self._c_to_f(record.battery_temp_c)
        self.temps_card.value_lbl.setText(f"{cool_f:.0f}°F")
        self.temps_card.sub_lbl.setText(f"COOLANT | IAT {iat_f:.0f}°F | AMB {amb_f:.0f}°F")

        warnings: List[str] = list(getattr(record, "warnings", []) or [])
        self.volt_dtc_card.value_lbl.setText(f"{record.battery_voltage:.2f} V")
        if warnings:
            self.volt_dtc_card.sub_lbl.setText(f"⚠ {warnings[0]}")
            self.volt_dtc_card.sub_lbl.setStyleSheet("color: #FF2A55; font-size: 8pt; font-weight: bold; border: none; background: transparent;")
        else:
            self.volt_dtc_card.sub_lbl.setText("MIL OFF • 0 DTCs")
            self.volt_dtc_card.sub_lbl.setStyleSheet("color: #00F5A0; font-size: 8pt; border: none; background: transparent;")

        load_pct = (record.battery_power_kw / 120.0) * 100.0 if record.battery_power_kw else 0.0
        map_kpa = extra.get("map_kpa", 0.0)
        baro_kpa = extra.get("baro_kpa", 0.0)
        self.air_load_card.value_lbl.setText(f"{load_pct:.0f}% LOAD")
        self.air_load_card.sub_lbl.setText(f"MAP {map_kpa:.0f} kPa | BARO {baro_kpa:.0f} kPa")

        timing = extra.get("timing_advance_deg", 0.0)
        cat1_f = self._c_to_f(extra.get("catalyst_b1_c", 0.0))
        cat2_f = self._c_to_f(extra.get("catalyst_b2_c", 0.0))
        self.ign_cat_card.value_lbl.setText(f"{timing:+.1f}° ADV")
        self.ign_cat_card.sub_lbl.setText(f"CAT B1 {cat1_f:.0f}°F | B2 {cat2_f:.0f}°F")

        run_s = int(extra.get("engine_run_time_s", 0))
        mins, secs = divmod(run_s, 60)
        self.run_card.value_lbl.setText(f"{record.throttle_pct:.0f}% PEDAL")
        self.run_card.sub_lbl.setText(f"RUN TIME {mins:02d}:{secs:02d}")
