"""
Device Configuration using Pydantic BaseSettings

This module defines device configurations for Home Assistant integration.
Devices are configured with unique names and types (wp, hw, battery, ev).
Multiple devices of the same type can be configured.

Configuration is loaded from environment variables or config files.
"""

from typing import Dict, List, Optional, Literal, Any, Union
from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict, JsonConfigSettingsSource, PydanticBaseSettingsSource
import json
import os


# Device Types
DeviceType = Literal["wp", "hw", "battery", "ev"]


# Action Models
class MQTTAction(BaseModel):
    """MQTT action configuration."""
    topic: str
    topic_get: Optional[str] = None
    payload: Union[str, int, float]
    payload_check: Optional[Union[str, int, float]] = None


class EntityAction(BaseModel):
    """Entity service call action configuration."""
    service: str
    entity_id: str
    value: Optional[Union[str, int, float]] = None
    option: Optional[str] = None
    value_check: Optional[Union[str, int, float]] = None
    state_attribute: Optional[str] = None


class ActionSet(BaseModel):
    """Set of actions (MQTT and/or entity actions)."""
    mqtt: List[MQTTAction] = Field(default_factory=list)
    entity: List[EntityAction] = Field(default_factory=list)


class EntityCondition(BaseModel):
    """A single comparison against a Home Assistant entity's state or attribute."""
    entity_id: str = Field(..., description="Home Assistant entity to read")
    state_attribute: Optional[str] = Field(default=None, description="Read this attribute instead of the entity state")
    operator: Literal["<", "<=", ">", ">=", "==", "!=", "in", "not_in"] = Field(..., description="Comparison operator")
    value: Union[str, int, float, List[Union[str, int, float]]] = Field(..., description="Value to compare against; use a list for 'in'/'not_in'")


class ConditionGroup(BaseModel):
    """A flat group of entity conditions combined with a single boolean operator (no nesting)."""
    logic: Literal["and", "or"] = Field(default="and", description="How to combine the conditions")
    conditions: List[EntityCondition] = Field(default_factory=list, description="Leaf conditions to evaluate")


class ComfortWindow(BaseModel):
    """A time-of-day window raising the minimum comfort temperature (used by WP pre-heating).

    ``start``/``end`` are local ``HH:MM`` strings; a window may wrap past midnight (``end`` <=
    ``start``, e.g. a sleep window 23:00–06:30). ``days`` restricts it to certain weekdays
    (``mon``..``sun``); empty means every day. Slots matched by several windows take the highest
    ``min_temp``.
    """
    start: str = Field(..., description="Window start time HH:MM (local)")
    end: str = Field(..., description="Window end time HH:MM (local); may wrap past midnight")
    min_temp: float = Field(..., description="Minimum room temperature within this window (°C)")
    days: List[str] = Field(default_factory=list, description="Weekdays (mon..sun) this applies to; empty = every day")


class LoadManagementActions(BaseModel):
    """Load management specific actions."""
    switch_to_single_phase: Optional[ActionSet] = None
    switch_to_three_phase: Optional[ActionSet] = None
    apply_limit: Optional[ActionSet] = None


class LoadManagement(BaseModel):
    """Load management configuration for a device."""
    instantaneous_load_entity: str
    instantaneous_load_entity_unit: str = "W"
    load_priority: int = 999
    load_limiter_entity: str
    load_maximum_watts: Union[str, int, float]
    charge_sign: Literal["positive", "negative"] = "positive"
    automated_phase_switching: bool = False
    apply_limit_actions: LoadManagementActions = Field(default_factory=LoadManagementActions)


class Device(BaseModel):
    """Individual device configuration."""
    name: str = Field(..., description="Unique device name")
    type: DeviceType = Field(..., description="Device type")
    enable_load_management: bool = False
    load_management: Optional[LoadManagement] = None
    # Generic start/stop actions (used by wp, hw, ev)
    start: ActionSet = Field(default_factory=ActionSet)
    stop: ActionSet = Field(default_factory=ActionSet)
    # Battery-specific actions (only used when type='battery')
    charge_start: Optional[ActionSet] = None
    charge_stop: Optional[ActionSet] = None
    discharge_start: Optional[ActionSet] = None
    discharge_stop: Optional[ActionSet] = None
    solar_only_start: Optional[ActionSet] = None
    solar_only_stop: Optional[ActionSet] = None
    block_grid_export_start: Optional[ActionSet] = None
    block_grid_export_stop: Optional[ActionSet] = None
    grid_export_switch_entity: Optional[str] = Field(
        default=None,
        description="Switch entity whose OFF state means grid export is blocked and PV is being "
                    "curtailed. Used to exclude curtailed hours from solar-production training so "
                    "the forecast is not misled by suppressed output. If unset, falls back to the "
                    "entity in block_grid_export_stop.",
    )
    price_based_solar_grid_export: bool = Field(default=False, description="Block solar grid export during negative-price slots")
    grid_export_block_threshold: float = Field(default=0.0, description="Block grid export when price is below this threshold (€/kWh). Default 0 blocks only at negative prices.")
    # Battery-specific configuration (only used when type='battery')
    battery_soc_entity: Optional[str] = Field(default=None, description="Home Assistant entity for battery state of charge (%)")
    battery_capacity_kwh: Optional[float] = Field(default=None, description="Battery capacity in kWh")
    battery_charge_speed_kw: Optional[float] = Field(default=None, description="Battery charge speed in kW")
    battery_min_soc_percent: Optional[float] = Field(default=20.0, description="Minimum battery SOC in percent")
    battery_max_soc_percent: Optional[float] = Field(default=80.0, description="Maximum battery SOC in percent")
    # WP and HW optimization parameters (only used when type='wp' or type='hw')
    block_hours: Optional[float] = Field(default=None, description="Minimum runtime when turned on (hours)")
    min_gap_hours: Optional[float] = Field(default=None, description="Minimum gap between runs (hours)")
    max_gap_hours: Optional[float] = Field(default=None, description="Maximum gap between runs (hours)")
    # WP runtime calculation sensors (only used when type='wp')
    inside_temp_sensor: Optional[str] = Field(default=None, description="Inside temperature sensor entity ID")
    outside_temp_sensor: Optional[str] = Field(default=None, description="Outside temperature sensor entity ID")
    heatpump_status_sensor: Optional[str] = Field(default=None, description="Heat pump on/off status sensor entity ID")
    # WP temperature-based optimization disable threshold (only used when type='wp')
    disable_optimization_above_avg_temp: Optional[float] = Field(default=None, description="Disable WP optimization when 48h average outside temperature exceeds this value (°C). None means always optimize.")
    # WP thermal pre-heating (setpoint LP) — opt-in alternative to the block/min-gap/max-gap MILP.
    # When enabled, the heat pump is planned by optimization/thermal_preheat.py: a whole-horizon LP
    # chooses a room-temperature setpoint per slot that pre-charges the slab in cheap/solar hours
    # and coasts through price peaks down to the comfort floor, re-solved every 15 min against the
    # measured room temperature (inside_temp_sensor). Requires inside_temp_sensor; the device's
    # `start` action must set the zone to the planned value via the `{setpoint}` expression (e.g.
    # a quick-veto temperature). See documentation/heat_pump_preheat.md.
    wp_preheat_enabled: bool = Field(default=False, description="Use the thermal-mass setpoint LP instead of the block scheduler for this heat pump")
    preheat_max_setpoint: float = Field(default=22.0, description="Highest room setpoint the planner may command when pre-heating (°C)")
    preheat_comfort_default_min_temp: float = Field(default=19.5, description="Minimum room temperature when no comfort window matches (°C) — the 'away'/default floor")
    preheat_comfort_windows: List[ComfortWindow] = Field(default_factory=list, description="Occupancy windows raising the minimum room temperature at certain times/days")
    preheat_setpoint_resolution: float = Field(default=0.5, description="Rounding step for the commanded setpoint (°C)")
    preheat_penalty_per_c: float = Field(default=0.0, description="Extra cost per °C above the comfort floor per slot (EUR) — a linear stand-in for the lower COP of carrying the slab hotter; 0 disables")
    preheat_smoothing_weight: float = Field(default=0.1, description="L1 penalty (EUR per kWh of slot-to-slot heat-rate change) that keeps the heat pump at a consistent temperature in flat-price periods instead of cycling on/off. Higher = steadier (only coasts on bigger price gaps); 0 disables")
    preheat_peak_coast_enabled: bool = Field(default=True, description="Reshape commands around price peaks so a real (deadband) heat pump pre-heats in the cheap slots BEFORE a peak and coasts through it with the pump off, instead of cycling at the comfort floor during the peak. Fires only where the optimizer's own chosen buffer is worth a discrete setpoint step (a genuinely profitable peak), so modest peaks are left as a gentle hold — it never heats on a peak too small to pay for it. Set False to command the raw per-slot optimum")
    # Thermal (first-order RC) model parameters, all in *metered heat* (the pump's yield, kW_th) so
    # electricity = heat / COP. Defaults fitted 2026-12-03 for this house from 10 days of ebusd
    # history (room temp, outside temp, `hmu_currentyieldpower`): 24 h-ahead room-temp RMSE 0.16 °C
    # vs 0.44 °C (+0.57 °C bias) for the previous UA=0.024/C=6 set, which had been fitted against the
    # electricity counter and so under-stated cold-day demand. Re-fit with scripts/fit_thermal_model.py.
    thermal_heat_loss_kw_per_c: float = Field(default=0.173, description="Steady-state heat-loss coefficient UA (kW of heat per °C inside/outside difference)")
    thermal_heat_capacity_kwh_per_c: float = Field(default=52.0, description="Effective heat capacity (kWh of heat per °C) — energy to raise the house 1 °C. With UA it sets the coast rate (τ = C/UA ≈ 300 h here). Fit together with UA and the free gains from metered heat (scripts/fit_thermal_model.py); larger = slower to heat and to cool.")
    thermal_free_gain_kw: float = Field(default=0.79, description="Free heat gains (kW) from occupants, appliances, sun and ventilation heat recovery, offsetting the passive loss: heat demand ≈ UA·(Tin−Tout) − gains. 0 = none")
    thermal_max_heat_kw: float = Field(default=4.0, description="Heat the pump can deliver on average while enabled (kW), at 0 °C outside when thermal_max_heat_slope_kw_per_c is set, otherwise at any temperature. A weather-compensated pump runs a fixed heat curve, so the floor accepts ≈ k·(flow target − room); caps how fast the planner can pre-charge")
    thermal_max_heat_slope_kw_per_c: float = Field(default=-0.17, description="Change in deliverable heat per °C of outside temperature (kW/°C; negative = more heat when colder, as the heat curve raises the flow temperature). 0 = constant thermal_max_heat_kw")
    thermal_cop_ref: float = Field(default=4.0, description="Reference heating COP at thermal_cop_tout_ref outside temperature (metered: heat yield ÷ electricity)")
    thermal_cop_slope: float = Field(default=0.0, description="COP change per °C of outside temperature (higher when milder). Metered ≈ 0 for this low-flow-temperature floor system (COP ~4.0 from −8 to +10 °C)")
    thermal_cop_tout_ref: float = Field(default=7.0, description="Outside temperature (°C) at which COP equals thermal_cop_ref")
    # EV-specific options (only used when type='ev')
    solar_charge_only: bool = Field(default=False, description="When True, the EV charger is controlled by solar surplus only (bypasses the load watcher). Mutually exclusive with ev_deadline_charge_enabled — an EV device must set exactly one of the two to be scheduled at all.")
    ev_min_current_limit: float = Field(default=6.0, description="Minimum EV charging current in Amps")
    ev_max_current_limit: float = Field(default=16.0, description="Maximum EV charging current in Amps")
    ev_voltage_entity_l1: Optional[str] = Field(default=None, description="HA entity for L1 phase voltage (V). Defaults to 230 V if unset.")
    ev_voltage_entity_l2: Optional[str] = Field(default=None, description="HA entity for L2 phase voltage (V). Defaults to 230 V if unset.")
    ev_voltage_entity_l3: Optional[str] = Field(default=None, description="HA entity for L3 phase voltage (V). Defaults to 230 V if unset.")
    ev_single_phase_line: Literal["l1", "l2", "l3"] = Field(default="l1", description="Physical phase the charger uses when in single-phase mode. Determines which phase's voltage backs the 1-phase power calculation and which per-phase production/consumption reading is checked for the phase-balance switch.")
    ev_ready_to_charge_condition: Optional[ConditionGroup] = Field(
        default=None,
        description="When this condition is TRUE the EV counts as ready to charge (e.g. the charger is "
                    "connected and the car is below its target SOC). Two effects: (1) it overrides price-based "
                    "grid-export blocking: export is force-unblocked so the inverter runs at full production "
                    "for the EV; (2) with ev_deadline_charge_enabled, the deadline plan is only scheduled while "
                    "the EV is ready — otherwise it is computed and shown, but held back. Evaluated with "
                    "certainty only: if any referenced entity is unavailable/unknown, the EV counts as "
                    "not-ready. None disables both (deadline plans are then always scheduled).",
    )
    grid_export_unblock_condition: Optional[ConditionGroup] = Field(
        default=None,
        description="DEPRECATED — renamed to ev_ready_to_charge_condition. Still honoured when set.",
    )
    ev_charging_condition: Optional[ConditionGroup] = Field(
        default=None,
        description="How to tell this EV is actively charging, used by the battery-discharge guard "
                    "(block_battery_discharge_while_charging). Optional: when unset, charging is "
                    "detected from load_management.instantaneous_load_entity exceeding the load "
                    "watcher's threshold_power, which is what most chargers need. Configure it for a "
                    "charger whose status entity is a better signal than its power meter. Evaluated "
                    "with certainty only: an unavailable/unknown entity counts as not charging.",
    )
    block_battery_discharge_while_charging: bool = Field(
        default=False,
        description="When enabled, house-battery discharge is blocked (via each battery's "
                    "discharge_stop) while this EV is actively charging, and re-enabled (via "
                    "discharge_start) once it stops — but only for batteries that were actually "
                    "discharging when the block was taken. Applies to every charge mode (solar, "
                    "deadline, price-based, and manually started sessions).",
    )
    # EV solar-charge tuning (only used when type='ev' and solar_charge_only=True)
    solar_round_down: bool = Field(default=False, description="Round the charge limit DOWN to the level at/below the surplus (no grid import to round) instead of UP to the level above it.")
    solar_start_margin: float = Field(default=200.0, description="Extra surplus (W) above the minimum required before a solar charging session starts.")
    solar_stop_debounce: int = Field(default=3, description="Consecutive control cycles the surplus must stay below the minimum before the session stops (anti-flap).")
    solar_battery_soc_full: float = Field(default=0.0, description="Strict battery-first lockout: the EV will not start until every battery with a SOC entity reaches this percent, and stops if SOC later drops below (this - hysteresis). 0 disables (the battery still keeps priority via the surplus calculation).")
    solar_battery_soc_hysteresis: float = Field(default=5.0, description="Resume band (%) below 'full' before a stopped EV resumes (used with solar_battery_soc_full).")
    solar_block_battery_discharge: bool = Field(default=False, description="DEPRECATED — use block_battery_discharge_while_charging, which does the same thing for every charge mode instead of only solar. Setting this still enables it.")
    solar_phase_balance_switching: bool = Field(default=False, description="While charging single-phase, detect the EV's phase importing from the grid while the other two phases are exporting or idle (a sign the inverter can't rebalance across phases), and switch early to 3-phase to use the spare solar on those phases.")
    solar_phase_balance_import_threshold: float = Field(default=100.0, description="Minimum import (W) on the EV's phase to count as 'starved' for the phase-balance switch.")
    solar_phase_balance_export_margin: float = Field(default=0.0, description="The other two phases must each be at or above this net export (W) - i.e. not importing - to count as having spare solar for the phase-balance switch.")
    solar_phase_balance_debounce: int = Field(default=2, description="Consecutive control cycles the phase imbalance must persist before forcing an early switch to 3-phase (anti-flap).")
    # EV deadline-charging mode (only used when type='ev'; mutually exclusive with solar_charge_only)
    ev_deadline_charge_enabled: bool = Field(default=False, description="When True, EV charging is scheduled to reach a target SOC by a deadline using cheapest-slot selection. Mutually exclusive with solar_charge_only.")
    ev_soc_entity: Optional[str] = Field(default=None, description="Home Assistant entity for the EV's current state of charge (%). Mirrors battery_soc_entity.")
    ev_battery_capacity_kwh: Optional[float] = Field(default=None, description="EV usable battery capacity in kWh. Required for ev_deadline_charge_enabled; used to convert the SOC gap into an energy target.")
    ev_deadline_charge_power_kw: Optional[float] = Field(default=None, description="Assumed charging power (kW) delivered during one 'on' slot, used only for planning how many slots are needed. Actual delivered power is still governed by load management/EvCharger. If unset, estimated from ev_max_current_limit at 230V single-phase.")
    ev_deadline_target_soc_entity: Optional[str] = Field(default=None, description="HA input_number entity holding the user's target SOC (%) for deadline charging.")
    ev_deadline_target_time_entity: Optional[str] = Field(default=None, description="HA input_datetime entity holding the user's 'charge by' deadline. A time-only helper (has_time, no has_date) is treated as a recurring daily deadline (rolls to the next occurrence); a full date+time helper is treated as a one-off absolute deadline.")

    @model_validator(mode="after")
    def _migrate_deprecated_fields(self):
        """Fold deprecated field names into their replacements.

        Keeps existing ``/data/options.json`` files working unchanged; from here on only
        the new names are read anywhere in the codebase.
        """
        if self.solar_block_battery_discharge and not self.block_battery_discharge_while_charging:
            self.block_battery_discharge_while_charging = True
        if self.grid_export_unblock_condition and not self.ev_ready_to_charge_condition:
            self.ev_ready_to_charge_condition = self.grid_export_unblock_condition
        return self

    @model_validator(mode="after")
    def _check_ev_deadline_solar_exclusive(self):
        if self.ev_deadline_charge_enabled and self.solar_charge_only:
            raise ValueError(
                f"Device '{self.name}': ev_deadline_charge_enabled and solar_charge_only are mutually exclusive"
            )
        return self

    @model_validator(mode="after")
    def _check_wp_preheat_contract(self):
        """Fail fast on a pre-heating heat pump that can't actually be controlled.

        The planner steers the zone by writing a per-slot setpoint through the device's ``start``
        action via the ``{setpoint}`` expression, and re-solves against ``inside_temp_sensor``. A
        constant start payload would silently override the plan with a fixed temperature, and a
        missing room sensor leaves nothing to track — both are misconfigurations, not quiet
        degradations, so reject them at load time.
        """
        if not self.wp_preheat_enabled:
            return self
        if not self.inside_temp_sensor:
            raise ValueError(
                f"Device '{self.name}': wp_preheat_enabled requires inside_temp_sensor (the room "
                f"temperature the plan tracks)"
            )
        payloads = [str(m.payload) for m in self.start.mqtt]
        values = [str(e.value) for e in self.start.entity if e.value is not None]
        values += [str(e.option) for e in self.start.entity if e.option is not None]
        if not any('{setpoint}' in s for s in payloads + values):
            raise ValueError(
                f"Device '{self.name}': wp_preheat_enabled requires the start action to set the "
                f"zone from the planned value — include '{{setpoint}}' in a start MQTT payload or "
                f"entity value (e.g. a quick-veto temperature)"
            )
        return self


class DevicesConfig(BaseSettings):
    """Main devices configuration."""
    model_config = SettingsConfigDict(
        env_prefix='DEVICES_',
        env_nested_delimiter='__',
        extra='ignore'
    )
    
    devices: List[Device] = Field(default_factory=list)
    
    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Customize settings sources to include JSON file."""
        return (
            init_settings,
            JsonConfigSettingsSource(settings_cls, json_file='/data/options.json'),
            env_settings,
            file_secret_settings,
        )
    
    def get_device_by_name(self, name: str) -> Optional[Device]:
        """Get a device by its unique name."""
        for device in self.devices:
            if device.name == name:
                return device
        return None
    
    def get_devices_by_type(self, device_type: DeviceType) -> List[Device]:
        """Get all devices of a specific type."""
        return [d for d in self.devices if d.type == device_type]


# Load default configuration from file if it exists
def load_default_config() -> DevicesConfig:
    """Load default device configuration from config file or create empty config."""
    config_path = "/data/options.json"
    
    # Try to load from file
    if os.path.exists(config_path):
        try:
            with open(config_path, 'r') as f:
                data = json.load(f)
                if 'devices' in data:
                    return DevicesConfig(devices=data['devices'])
        except Exception as e:
            print(f"Warning: Could not load devices config from {config_path}: {e}")
    
    # Create default config with example devices (backward compatible)
    default_devices = [
        Device(
            name="wp",
            type="wp",
            inside_temp_sensor="sensor.ebusd_700_z2roomtemp",
            outside_temp_sensor="sensor.ebusd_700_displayedoutsidetemp",
            #heatpump_status_sensor="sensor.ebusd_700_hc2pumpstatus_2",
            enable_load_management=False,
            # Thermal pre-heating: the LP drives the zone 2 quick-veto setpoint per slot
            # ({setpoint} below), pre-charging the slab in cheap/solar hours and coasting through
            # price peaks to the comfort floor. See documentation/heat_pump_preheat.md.
            wp_preheat_enabled=True,
            preheat_max_setpoint=22.0,
            preheat_comfort_default_min_temp=19.5,
            preheat_comfort_windows=[
                ComfortWindow(start="23:00", end="06:30", min_temp=19.5),                    # asleep
                # Home windows temporarily lowered 20.5 -> 19.5 for the 2026-12-03 price spike;
                # restore to 20.5 afterwards.
                ComfortWindow(start="06:30", end="08:30", min_temp=19.5),                    # home morning
                ComfortWindow(start="17:00", end="23:00", min_temp=19.5),                    # home evening
                ComfortWindow(start="08:30", end="17:00", min_temp=19.5, days=["sat", "sun"]),  # home weekends
            ],
            start=ActionSet(mqtt=[
                MQTTAction(topic="ebusd/700/z2sfmode/set", topic_get="ebusd/700/z2sfmode/get", payload="veto"),
                MQTTAction(topic="ebusd/700/z2quickvetotemp/set", topic_get="ebusd/700/z2quickvetotemp/get", payload="{setpoint}")
            ]),
            stop=ActionSet(mqtt=[
                MQTTAction(topic="ebusd/700/z2sfmode/set", topic_get="ebusd/700/z2sfmode/get", payload="auto"),
                MQTTAction(topic="ebusd/700/z2quickvetotemp/set", topic_get="ebusd/700/z2quickvetotemp/get", payload="20")
            ])
        ),
        Device(
            name="hw",
            type="hw",
            enable_load_management=False,
            start=ActionSet(mqtt=[
                MQTTAction(topic="ebusd/700/HwcTempDesired/set", topic_get="ebusd/700/HwcTempDesired/get", payload="60")
            ]),
            stop=ActionSet(mqtt=[
                MQTTAction(topic="ebusd/700/HwcTempDesired/set", topic_get="ebusd/700/HwcTempDesired/get", payload="50")
            ])
        ),
        Device(
            name="battery",
            type="battery",
            enable_load_management=True,
            battery_soc_entity="sensor.deye_battery_soc",
            #battery_soc_entity="input_number.battery_soc_simulation",  # Use helper instead of real sensor
            battery_capacity_kwh=14.3,
            battery_charge_speed_kw=3.5,
            battery_min_soc_percent=10.0,
            # LP ceiling only — the LP decides how far to actually charge. Keep the Deye
            # prog*_capacity values in charge_start / discharge_stop / solar_only_stop equal to
            # this, or the inverter stops grid-charging (or leaks a "hold" slot) below it.
            battery_max_soc_percent=90.0,
            load_management=LoadManagement(
                instantaneous_load_entity="sensor.deye_battery_power",
                instantaneous_load_entity_unit="W",
                load_priority=1,
                load_limiter_entity="select.device_load_limit",
                load_maximum_watts="3500",
                charge_sign="negative",
                automated_phase_switching=False,
                apply_limit_actions=LoadManagementActions(
                    apply_limit=ActionSet(entity=[
                        EntityAction(
                            service="number/set_value",
                            entity_id="number.deye_battery_max_charge_current",
                            value="{int(round((limit_watts/51.2), 0))}"
                        )
                    ])
                )
            ),
            charge_start=ActionSet(entity=[
                EntityAction(service="number/set_value", entity_id="number.deye_prog1_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog2_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog3_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog4_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog5_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog6_capacity", value=90),
                EntityAction(service="select/select_option", entity_id="select.deye_prog1_charge", option="Allow Grid"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog2_charge", option="Allow Grid"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog3_charge", option="Allow Grid"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog4_charge", option="Allow Grid"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog5_charge", option="Allow Grid"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog6_charge", option="Allow Grid"),
            ]),
            charge_stop=ActionSet(entity=[
                EntityAction(service="select/select_option", entity_id="select.deye_prog1_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog2_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog3_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog4_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog5_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog6_charge", option="No Grid or Gen"),
            ]),
            discharge_start=ActionSet(entity=[
                EntityAction(service="number/set_value", entity_id="number.deye_prog1_capacity", value=10),
                EntityAction(service="number/set_value", entity_id="number.deye_prog2_capacity", value=10),
                EntityAction(service="number/set_value", entity_id="number.deye_prog3_capacity", value=10),
                EntityAction(service="number/set_value", entity_id="number.deye_prog4_capacity", value=10),
                EntityAction(service="number/set_value", entity_id="number.deye_prog5_capacity", value=10),
                EntityAction(service="number/set_value", entity_id="number.deye_prog6_capacity", value=10),
                EntityAction(service="select/select_option", entity_id="select.deye_prog1_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog2_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog3_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog4_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog5_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog6_charge", option="No Grid or Gen"),
            ]),
            discharge_stop=ActionSet(entity=[
                EntityAction(service="number/set_value", entity_id="number.deye_prog1_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog2_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog3_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog4_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog5_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog6_capacity", value=90),
            ]),
            solar_only_start=ActionSet(entity=[
                EntityAction(service="number/set_value", entity_id="number.deye_prog1_capacity", value=15),
                EntityAction(service="number/set_value", entity_id="number.deye_prog2_capacity", value=15),
                EntityAction(service="number/set_value", entity_id="number.deye_prog3_capacity", value=15),
                EntityAction(service="number/set_value", entity_id="number.deye_prog4_capacity", value=15),
                EntityAction(service="number/set_value", entity_id="number.deye_prog5_capacity", value=15),
                EntityAction(service="number/set_value", entity_id="number.deye_prog6_capacity", value=15),
                EntityAction(service="select/select_option", entity_id="select.deye_prog1_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog2_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog3_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog4_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog5_charge", option="No Grid or Gen"),
                EntityAction(service="select/select_option", entity_id="select.deye_prog6_charge", option="No Grid or Gen"),
            ]),
            solar_only_stop=ActionSet(entity=[
                EntityAction(service="number/set_value", entity_id="number.deye_prog1_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog2_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog3_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog4_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog5_capacity", value=90),
                EntityAction(service="number/set_value", entity_id="number.deye_prog6_capacity", value=90),
            ]),
            block_grid_export_start=ActionSet(entity=[
                EntityAction(service="switch/turn_off", entity_id="switch.deye_solar_export"),
                
            ]),
            block_grid_export_stop=ActionSet(entity=[
                EntityAction(service="switch/turn_on", entity_id="switch.deye_solar_export"),
            ]),
            price_based_solar_grid_export=True,
            grid_export_block_threshold=0.015
        ),
        Device(
            name="ev",
            type="ev",
            solar_charge_only=False,
            ev_deadline_charge_enabled=True,
            ev_soc_entity="sensor.id_7_tourer_pro_accu",
            ev_battery_capacity_kwh=77.0,
            ev_deadline_charge_power_kw=5.0,
            ev_deadline_target_soc_entity="input_number.ev_deadline_target_soc",
            ev_deadline_target_time_entity="input_datetime.ev_deadline_target_time",
            enable_load_management=True,
            # EV solar-charge tuning (all optional; defaults shown for illustration)
            solar_round_down=False,
            solar_start_margin=200.0,
            solar_stop_debounce=3,
            solar_battery_soc_full=0.0,
            solar_battery_soc_hysteresis=5.0,
            block_battery_discharge_while_charging=True,
            ev_min_current_limit=6.0,
            ev_max_current_limit=16.0,
            ev_voltage_entity_l1="sensor.peblar_ev_charger_spanning_fase_1",
            ev_voltage_entity_l2="sensor.peblar_ev_charger_spanning_fase_2",
            ev_voltage_entity_l3="sensor.peblar_ev_charger_spanning_fase_3",
            ev_single_phase_line="l2",
            solar_phase_balance_switching=True,
            solar_phase_balance_import_threshold=100.0,
            solar_phase_balance_export_margin=0.0,
            solar_phase_balance_debounce=2,
            # Unblock grid export while the car is below 79% AND the charger is charging or suspended.
            ev_ready_to_charge_condition=ConditionGroup(
                logic="and",
                conditions=[
                    EntityCondition(entity_id="sensor.id_7_tourer_pro_accu", operator="<", value=79),
                    EntityCondition(entity_id="sensor.peblar_ev_charger_status", operator="in", value=["charging", "suspended"]),
                ],
            ),
            # The car is *actually* charging right now (as opposed to merely ready to). Drives
            # the "charging now" status in the web UI / HA card and the battery-discharge guard.
            # Optional: without it, charging is inferred from the power meter in
            # load_management.instantaneous_load_entity below.
            ev_charging_condition=ConditionGroup(
                conditions=[
                    EntityCondition(entity_id="sensor.peblar_ev_charger_status", operator="==", value="charging"),
                ],
            ),
            load_management=LoadManagement(
                instantaneous_load_entity="sensor.peblar_ev_charger_vermogen",
                instantaneous_load_entity_unit="W",
                load_priority=2,
                load_limiter_entity="select.device_load_limit",
                load_maximum_watts="6000",
                charge_sign="positive",
                automated_phase_switching=True,
                apply_limit_actions=LoadManagementActions(
                    switch_to_single_phase=ActionSet(entity=[
                        EntityAction(service="switch/turn_on", entity_id="switch.peblar_ev_charger_dwing_enkelvoudige_fase_af")
                    ]),
                    switch_to_three_phase=ActionSet(entity=[
                        EntityAction(service="switch/turn_off", entity_id="switch.peblar_ev_charger_dwing_enkelvoudige_fase_af")
                    ]),
                    apply_limit=ActionSet(entity=[
                        EntityAction(
                            service="number/set_value",
                            entity_id="number.peblar_ev_charger_laadlimiet",
                            value="{int(round(limit_watts / (three_phase*400*sqrt(3)+single_phase*230), 0))}"
                        )
                    ])
                )
            ),
            start=ActionSet(entity=[
                EntityAction(service="switch/turn_on", entity_id="switch.peblar_ev_charger_opladen")
            ]),
            stop=ActionSet(entity=[
                EntityAction(service="switch/turn_off", entity_id="switch.peblar_ev_charger_opladen")
            ])
        )
    ]
    
    return DevicesConfig(devices=default_devices)


# Global instance
devices_config = load_default_config()