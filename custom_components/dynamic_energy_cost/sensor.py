"""Class representing a Dynamic Energy Costs sensors."""

from decimal import Decimal, InvalidOperation
import logging
import math
import voluptuous as vol

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_platform,
    entity_registry as er,
)
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import (
    ExtraStoredData,
    RestoredExtraData,
    RestoreEntity,
)
from homeassistant.util import slugify
from homeassistant.util.dt import now

try:
    from homeassistant.helpers.device import async_entity_id_to_device
except ImportError:
    async_entity_id_to_device = None

from .const import (
    ATTR_PRICE_SOURCE,
    ATTR_SOURCE,
    QUARTERLY,
    HOURLY,
    DAILY,
    DOMAIN,
    ELECTRICITY_PRICE_SENSOR,
    ENERGY_SENSOR,
    MANUAL,
    MONTHLY,
    POWER_SENSOR,
    SERVICE_RESET_COST,
    SERVICE_CALIBRATE,
    WEEKLY,
    YEARLY,
)
from . import (
    get_entry_config,
    get_interval_cost_unique_id,
    get_realtime_unique_id,
    get_selected_sensors,
)
from .entity import BaseUtilitySensor

INTERVALS = [QUARTERLY, HOURLY, DAILY, WEEKLY, MONTHLY, YEARLY, MANUAL]

_LOGGER = logging.getLogger(__name__)
REALTIME_COST_PRECISION = Decimal("0.0001")
# Accumulated interval cost keeps more decimals than the realtime rate so that
# small loads, whose per-update increment is well below 0.0001, still add up
# instead of rounding away to nothing (#237).
ACCUMULATED_COST_PRECISION = Decimal("0.00000001")
# Key of the full total saved with a power-based cost sensor's state.
ACCRUED_COST = "accrued_cost"


def _resolve_source_device(hass: HomeAssistant, source_entity_id: str):
    """Return the DeviceEntry for a source entity, or None."""
    if not source_entity_id:
        return None
    if async_entity_id_to_device is not None:
        return async_entity_id_to_device(hass, source_entity_id)
    # HA < 2025.8 fallback
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get(source_entity_id)
    if entry and entry.device_id:
        dev_reg = dr.async_get(hass)
        return dev_reg.async_get(entry.device_id)
    return None


def _strip_name_prefix(name: str, prefix: str) -> str:
    """Remove a matching, whole-word prefix without changing the channel label."""
    words = name.split()
    prefix_words = prefix.split()
    if [word.casefold() for word in words[: len(prefix_words)]] == [
        word.casefold() for word in prefix_words
    ]:
        return " ".join(words[len(prefix_words) :])
    return name


def _source_base_name(
    hass: HomeAssistant, source_entity_id: str, device_entry, measurement: str
) -> str:
    """Return the consumption channel name, relative to its source device.

    Entity IDs can contain area, floor, parent device and device names.
    Prefer the entity registry's actual name instead of parsing those IDs.
    Preserve the old naming for sources without a device.
    """
    object_id = source_entity_id.split(".")[-1]
    if device_entry is None:
        return " ".join(
            word
            for word in object_id.replace("_", " ").split()
            if word.lower() != measurement
        ).title()

    entry = er.async_get(hass).async_get(source_entity_id)
    name = None
    if entry is not None:
        name = entry.name if entry.name is not None else entry.original_name
        if entry.has_entity_name:
            # A named source with has_entity_name is already device-relative.
            # A source with no name represents the device's main function.
            name = name or ""
    if name is None:
        # Older integrations may have no registry name. Use the display name
        # when available, then fall back to the source object ID.
        state = hass.states.get(source_entity_id)
        name = state.attributes.get("friendly_name") if state else None
        if name is None:
            name = object_id.replace("_", " ").title()
            area_id = (entry.area_id if entry else None) or device_entry.area_id
            if area_id and (area := ar.async_get(hass).async_get_area(area_id)):
                name = _strip_name_prefix(name, slugify(area.name).replace("_", " "))

    # Legacy source integrations may include a device name in their entity
    # names. Strip only a known device prefix; retain meaningful channel names.
    if entry is None or not entry.has_entity_name:
        device_names = {
            device_name
            for device_name in (device_entry.name, device_entry.name_by_user)
            if device_name
        }
        for device_name in sorted(device_names, key=len, reverse=True):
            stripped = _strip_name_prefix(name, device_name)
            if stripped == name:
                stripped = _strip_name_prefix(
                    name, slugify(device_name).replace("_", " ")
                )
            if stripped != name:
                name = stripped
                break

    # The cost sensor names supply the interval and measurement type themselves.
    words = name.split()
    if words and words[-1].casefold() == measurement:
        words.pop()
        if measurement == "energy" and words and words[-1].casefold() == "daily":
            words.pop()
    return " ".join(words)


def _cost_name(base_name: str, suffix: str) -> str:
    """Join an optional consumption channel and a cost sensor name."""
    return f"{base_name} {suffix}" if base_name else suffix


def _fallback_device_info(config_entry, device_name, device_entry):
    """Return fallback device info when source sensor has no device.

    Each sensor class must call this with its *own* device_entry to
    avoid coupling to another entity's mutable runtime state.
    """
    if device_entry is not None:
        return None
    return {
        "identifiers": {(DOMAIN, config_entry.entry_id)},
        "name": device_name,
        "manufacturer": "Custom Integration",
    }


def interval_display_name(interval: str) -> str:
    """Return a user-facing label for an interval."""
    if interval == QUARTERLY:
        return "15-Minute"

    return interval.replace("_", " ").title()


def _is_finite_number(value) -> bool:
    """Return True when value coerces to a finite float.

    Local replacement for ``homeassistant.helpers.template.is_number``,
    which was relocated into a Jinja2 extension in HA 2026.5 (PR #167280)
    and is no longer importable.  Mirrors the original behaviour
    (rejects ``inf``/``nan`` and unparseable values).
    """
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def validate_is_number(value):
    """Validate value is a number."""
    if _is_finite_number(value):
        return value
    raise vol.Invalid("Value is not a number")


_ENERGY_UNIT_TO_KWH: dict[str, float] = {
    "Wh": 0.001,
    "kWh": 1.0,
    "MWh": 1000.0,
}


def _energy_unit_conversion_factor(state) -> float:
    """Return the factor to convert the energy sensor's unit to kWh.

    Defaults to 1.0 (kWh) when the unit is missing or unrecognised.
    """
    if state is None:
        return 1.0
    unit = state.attributes.get("unit_of_measurement", "kWh")
    return _ENERGY_UNIT_TO_KWH.get(unit, 1.0)


_POWER_UNIT_TO_KW: dict[str, float] = {
    "W": 0.001,
    "kW": 1.0,
    "MW": 1000.0,
}


def _power_unit_conversion_factor(state) -> float:
    """Return the factor to convert the power sensor's unit to kW.

    Defaults to 0.001 (W → kW) when the unit is missing or unrecognised,
    matching the historical behaviour where W was assumed.
    """
    if state is None:
        return 0.001
    unit = state.attributes.get("unit_of_measurement", "W")
    return _POWER_UNIT_TO_KW.get(unit, 0.001)


_PRICE_UNIT_TO_PER_KWH: dict[str, float] = {
    "wh": 1000.0,
    "kwh": 1.0,
    "mwh": 0.001,
}


def _price_unit_conversion_factor(state) -> float:
    """Return the factor to convert a price sensor's value to currency/kWh.

    Parses unit_of_measurement (e.g. ``EUR/MWh``) and extracts the energy
    denominator after the last ``/``.  Supports Wh, kWh and MWh in any
    case.  Defaults to 1.0 when the unit is missing, has no slash, or
    the energy part is unrecognised.
    """
    if state is None:
        return 1.0
    unit = state.attributes.get("unit_of_measurement", "")
    if "/" not in unit:
        return 1.0
    energy_part = unit.rsplit("/", 1)[-1].strip().lower()
    return _PRICE_UNIT_TO_PER_KWH.get(energy_part, 1.0)


def _state_to_float(state) -> float | None:
    """Convert a Home Assistant state object to float if usable."""
    if state is None or state.state in (None, "unknown", "unavailable"):
        return None

    try:
        return float(state.state)
    except (TypeError, ValueError):
        return None


def _last_reset_changed(old_state, new_state) -> bool:
    """Detect a source-sensor reset via the ``last_reset`` attribute.

    Canonical signal for ``state_class=total`` resetting sensors (e.g. HA's
    ``utility_meter`` helper). Returns True when ``new_state.last_reset`` is
    set and differs from ``old_state.last_reset``.
    """
    if old_state is None or new_state is None:
        return False
    old_lr = old_state.attributes.get("last_reset")
    new_lr = new_state.attributes.get("last_reset")
    return new_lr is not None and old_lr != new_lr


def _source_decremented_total_increasing(
    current_state, last_known: float | None
) -> bool:
    """Detect a source-sensor reset via decrement on a ``total_increasing`` sensor.

    Per HA convention any decrease on a ``total_increasing`` sensor is a reset.
    Covers ESPHome ``total_daily_energy`` and most polling integrations that
    skip the explicit ``0`` reading (e.g. Deye Modbus).
    """
    if current_state is None or last_known is None:
        return False
    if current_state.attributes.get("state_class") != "total_increasing":
        return False
    try:
        return float(current_state.state) < last_known
    except (TypeError, ValueError):
        return False


async def register_entity_services():
    """Register custom services for energy cost sensors."""
    platform = entity_platform.async_get_current_platform()

    platform.async_register_entity_service(
        SERVICE_RESET_COST,
        {},  # No parameters for the service
        "async_reset",
    )

    platform.async_register_entity_service(
        SERVICE_CALIBRATE,
        {vol.Required("value"): validate_is_number},
        "async_calibrate",
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Sensor platform setup based on user configuration."""
    data = get_entry_config(config_entry)
    electricity_price_sensor = data[ELECTRICITY_PRICE_SENSOR]
    selected = get_selected_sensors(config_entry)
    sensors = []

    if data.get(POWER_SENSOR):
        # Setup power-based sensors
        power_sensor = data[POWER_SENSOR]
        real_time_cost_sensor = RealTimeCostSensor(
            hass,
            config_entry,
            electricity_price_sensor,
            power_sensor,
        )
        # Always add RealTimeCostSensor — normalization ensures it's in
        # selected whenever any power interval is selected.
        sensors.append(real_time_cost_sensor)

        selected_intervals = [i for i in INTERVALS if i in selected]
        utility_sensors = [
            PowerCostSensor(hass, real_time_cost_sensor, interval)
            for interval in selected_intervals
        ]
        sensors.extend(utility_sensors)

    if data.get(ENERGY_SENSOR):
        # Setup energy-based sensors
        energy_sensor = data[ENERGY_SENSOR]
        selected_intervals = [i for i in INTERVALS if i in selected]
        utility_sensors = [
            EnergyCostSensor(
                hass,
                config_entry,
                energy_sensor,
                electricity_price_sensor,
                interval,
            )
            for interval in selected_intervals
        ]
        sensors.extend(utility_sensors)

    if sensors:
        async_add_entities(sensors, False)
    else:
        _LOGGER.error("No sensors configured. Check your configuration")

    await register_entity_services()


def get_currency(hass: HomeAssistant):
    """Get the Home Assistant default currency."""
    currency = hass.config.currency
    if currency:
        _LOGGER.debug("Using Home Assistant default currency '%s'", currency)
        return currency

    _LOGGER.warning("No default currency set in Home Assistant")
    return None  # No default currency


class RealTimeCostSensor(SensorEntity):
    """Sensor that calculates energy cost in real-time based on power usage and electricity price."""

    _attr_should_poll = False

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        electricity_price_sensor_id: SensorEntity,
        power_sensor_id: SensorEntity,
    ) -> None:
        """Initialize the sensor."""
        self.hass = hass
        self._config_entry = config_entry
        self._electricity_price_sensor_id = electricity_price_sensor_id
        self._power_sensor_id = power_sensor_id
        self._state = Decimal(0)
        self._unit_of_measurement = None

        _LOGGER.debug(
            "Initialized Real Time Cost Sensor with price sensor: %s and power sensor: %s",
            electricity_price_sensor_id,
            power_sensor_id,
        )

        # Use relative names only when attaching to an existing source device.
        self.device_entry = _resolve_source_device(hass, power_sensor_id)
        self._attr_has_entity_name = self.device_entry is not None
        friendly_name = _source_base_name(
            hass, power_sensor_id, self.device_entry, "power"
        )
        self._base_name = _cost_name(friendly_name, "Real Time Energy Cost")
        self._device_name = _cost_name(friendly_name, "Dynamic Energy Cost")

    @property
    def unique_id(self):
        """Return a unique identifier for this sensor."""
        return get_realtime_unique_id(self._config_entry.entry_id)

    @property
    def device_info(self):
        """Fallback device info when source sensor has no device."""
        return _fallback_device_info(
            self._config_entry, self._device_name, self.device_entry
        )

    @property
    def name(self):
        """Return the name of the sensor."""
        return self._base_name

    @property
    def state(self):
        """Return the current state of the sensor."""
        return float(self._state)

    @property
    def unit_of_measurement(self):
        """Return the unit of measurement."""
        return self._unit_of_measurement

    @property
    def extra_state_attributes(self):
        """Name the sensors this cost is calculated from (#247)."""
        return {
            ATTR_SOURCE: self._power_sensor_id,
            ATTR_PRICE_SOURCE: self._electricity_price_sensor_id,
        }

    @callback
    def async_reset(self):
        """Handle reset, dummy to accept reset on device level."""

    @callback
    def handle_state_change(self, event: Event):
        """Handle changes to the electricity price or power usage."""
        entity_id = event.data["entity_id"]
        new_state = event.data.get("new_state")

        if new_state is None:
            _LOGGER.warning("State of %s is missing, skipping update", entity_id)
            return

        if new_state.state in ["unknown", "unavailable"]:
            _LOGGER.debug(
                "State of %s is '%s', skipping update", entity_id, new_state.state
            )
            return

        try:
            calculated_cost = self._calculate_cost_rate()
        except ValueError as e:
            _LOGGER.error("Error converting sensor data to float: %s", e)
            return

        if calculated_cost is None:
            _LOGGER.warning(
                "One or more sensor values are unavailable, skipping update"
            )
            return

        if calculated_cost != self._state:
            self._state = calculated_cost
            self.async_write_ha_state()
            _LOGGER.debug("Updated Real Time Energy Cost: %s EUR/h", calculated_cost)

    def _calculate_cost_rate(self) -> Decimal | None:
        """Return the cost per hour from the current price and power states.

        Returns None while either of them has no usable number.
        """
        price_state = self.hass.states.get(self._electricity_price_sensor_id)
        power_state = self.hass.states.get(self._power_sensor_id)
        electricity_price = _state_to_float(price_state)
        power_usage = _state_to_float(power_state)

        if electricity_price is None or power_usage is None:
            return None
        if not (math.isfinite(electricity_price) and math.isfinite(power_usage)):
            return None

        return (
            Decimal(str(electricity_price))
            * Decimal(str(_price_unit_conversion_factor(price_state)))
            * Decimal(str(power_usage))
            * Decimal(str(_power_unit_conversion_factor(power_state)))
        ).quantize(REALTIME_COST_PRECISION)

    async def async_added_to_hass(self):
        """Register callbacks when added to hass."""
        self._unit_of_measurement = f"{get_currency(self.hass)}/h"
        # Start from the current price and power when they are known. The
        # rate otherwise stays 0 until one of them changes, and the interval
        # sensors charge nothing meanwhile: after a restart, a steady load was
        # not counted until its power or the price next changed.
        try:
            rate = self._calculate_cost_rate()
        except (ValueError, ArithmeticError) as e:
            _LOGGER.error("Error calculating the starting cost rate: %s", e)
            rate = None
        if rate is not None:
            self._state = rate
        self.async_on_remove(
            async_track_state_change_event(
                self.hass,
                [self._electricity_price_sensor_id, self._power_sensor_id],
                self.handle_state_change,
            )
        )
        _LOGGER.info(
            "Callbacks registered for %s and %s",
            self._electricity_price_sensor_id,
            self._power_sensor_id,
        )


# -----------------------------------------------------------------------------------------------
# -----------------------------------------------------------------------------------------------
class EnergyCostSensor(RestoreEntity, BaseUtilitySensor):
    """Base sensor for handling energy cost data."""

    # These attributes change on every update. They stay on the entity (and
    # are restored after a restart), but recording them would store a new
    # attributes row with every state write (#242).
    _unrecorded_attributes = frozenset(
        {
            "cumulative_energy",
            "last_energy_reading",
            "cumulative_cost",
            "average_energy_cost",
        }
    )

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        energy_sensor_id: SensorEntity,
        price_sensor_id: SensorEntity,
        interval: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(hass, interval)
        self._config_entry = config_entry
        self._energy_sensor_id = energy_sensor_id
        self._price_sensor_id = price_sensor_id
        self._source_entity_id = energy_sensor_id
        self._price_entity_id = price_sensor_id
        self._last_energy_reading = None
        self._cumulative_energy = 0.0
        self._cumulative_cost = None  # updated on price change events and used for more precise cost calculations
        self._energy_to_kwh = (
            1.0  # resolved in async_added_to_hass from unit_of_measurement
        )

        _LOGGER.debug(
            "Sensor initialized with energy sensor ID %s and price sensor ID %s",
            energy_sensor_id,
            price_sensor_id,
        )

        self.device_entry = _resolve_source_device(hass, energy_sensor_id)
        self._attr_has_entity_name = self.device_entry is not None
        self._base_name = _source_base_name(
            hass, energy_sensor_id, self.device_entry, "energy"
        )
        self._name = _cost_name(
            self._base_name, f"{interval_display_name(self._interval)} Energy Cost"
        )
        self._device_name = _cost_name(self._base_name, "Dynamic Energy Cost")

    @property
    def unique_id(self):
        """Return a unique identifier for this sensor."""
        return get_interval_cost_unique_id(self._config_entry.entry_id, self._interval)

    @property
    def device_info(self):
        """Fallback device info when source sensor has no device."""
        return _fallback_device_info(
            self._config_entry, self._device_name, self.device_entry
        )

    @property
    def state_class(self):
        """Return the state class of this device, from SensorStateClass."""
        return SensorStateClass.TOTAL

    @property
    def extra_state_attributes(self):
        """Return the state attributes of the device."""
        attrs = super().extra_state_attributes or {}  # Ensure it's a dict
        attrs["cumulative_energy"] = self._cumulative_energy
        attrs["last_energy_reading"] = self._last_energy_reading
        attrs["cumulative_cost"] = self._cumulative_cost
        attrs["average_energy_cost"] = (
            self._state / self._cumulative_energy if self._cumulative_energy else 0.0
        )
        return attrs

    # -----------------------------------------------------------------------------------------------
    async def async_added_to_hass(self):
        """Load the last known state and subscribe to updates."""
        await super().async_added_to_hass()
        # Restore state if available
        self._unit_of_measurement = get_currency(self.hass)
        last_state = await self.async_get_last_state()

        if last_state and last_state.state not in ["unknown", "unavailable", None]:
            self._state = float(last_state.state)
            if last_state.attributes.get("last_reset") is not None:
                self._last_reset = last_state.attributes.get("last_reset")
            if last_state.attributes.get("last_energy_reading") is not None:
                self._last_energy_reading = float(
                    last_state.attributes.get("last_energy_reading")
                )
            if last_state.attributes.get("cumulative_energy") is not None:
                self._cumulative_energy = float(
                    last_state.attributes.get("cumulative_energy")
                )
            if last_state.attributes.get("cumulative_cost") is not None:
                self._cumulative_cost = float(
                    last_state.attributes.get("cumulative_cost")
                )
            else:
                # For backwards compatibility
                self._cumulative_cost = float(last_state.state)

        # Resolve unit conversion factor from the source energy sensor
        self._energy_to_kwh = _energy_unit_conversion_factor(
            self.hass.states.get(self._energy_sensor_id)
        )

        self.async_write_ha_state()
        # track energy sensor changes
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, self._energy_sensor_id, self._async_update_energy_event
            )
        )
        # track also the price sensor changes for more accuracy
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, self._price_sensor_id, self._async_update_price_event
            )
        )
        self.schedule_next_reset()

    # -----------------------------------------------------------------------------------------------
    # when there is a price change we recalculate the _cumulative_cost and sync the state to this clibrated value
    async def _async_update_price_event(self, event):
        """Handle price sensor state changes."""
        try:
            old_price_state = event.data.get("old_state")
            energy_state = self.hass.states.get(self._energy_sensor_id)
            current_energy = _state_to_float(energy_state)
            price = _state_to_float(old_price_state)

            if current_energy is None or price is None:
                _LOGGER.debug("One or more sensors are unavailable. Skipping update.")
                return

            if self._cumulative_cost is None:
                self._cumulative_cost = float(self._state)

            if self._last_energy_reading is None:
                _LOGGER.debug(
                    "Initializing energy baseline from current reading during price update."
                )
                self._last_energy_reading = current_energy
            elif _source_decremented_total_increasing(
                energy_state, self._last_energy_reading
            ):
                _LOGGER.debug(
                    "Source sensor reset detected during price update. "
                    "Re-initialising baseline to %s.",
                    current_energy,
                )
                self._last_energy_reading = current_energy
            else:
                energy_difference = current_energy - self._last_energy_reading
                energy_difference_kwh = energy_difference * self._energy_to_kwh
                price_to_kwh = _price_unit_conversion_factor(old_price_state)
                cost_increment = energy_difference_kwh * price * price_to_kwh
                self._cumulative_cost += cost_increment
                self._state = self._cumulative_cost
                self._cumulative_energy += energy_difference_kwh
                _LOGGER.debug(
                    f"Change in Energy price: cumulative cost {self._cumulative_cost} EUR and cumulative energy usage to {self._cumulative_energy} kWh"
                )
                self._last_energy_reading = current_energy
            self._async_publish_state()

        except Exception as e:
            _LOGGER.error("Failed to update energy costs due to an error: %s", str(e))

    # -----------------------------------------------------------------------------------------------
    # when there is a new energy reading we update our state based on the last _cumulative_cost (which is set on each price event)
    async def _async_update_energy_event(self, event):
        """Handle energy sensor state changes."""
        """Update the energy costs using the latest sensor states, adding both incremental as decremental costs."""
        try:
            new_state = event.data.get("new_state")
            old_state = event.data.get("old_state")
            current_energy = _state_to_float(new_state)
            price_state = self.hass.states.get(self._price_sensor_id)
            price = _state_to_float(price_state)
            # Re-resolve unit in case the sensor was unavailable at startup
            if self._energy_to_kwh == 1.0:
                self._energy_to_kwh = _energy_unit_conversion_factor(new_state)

            if current_energy is None or price is None:
                _LOGGER.debug("One or more sensors are unavailable. Skipping update.")
                return

            if self._cumulative_cost is None:
                self._cumulative_cost = float(self._state)

            source_was_reset = (
                current_energy == 0
                or _last_reset_changed(old_state, new_state)
                or _source_decremented_total_increasing(
                    new_state, self._last_energy_reading
                )
            )
            if source_was_reset or self._last_energy_reading is None:
                _LOGGER.debug(
                    "Source sensor reset detected or baseline missing. "
                    "Re-initialising baseline to %s.",
                    current_energy,
                )
                self._last_energy_reading = current_energy
                return

            energy_difference = current_energy - self._last_energy_reading
            energy_difference_kwh = energy_difference * self._energy_to_kwh
            price_to_kwh = _price_unit_conversion_factor(price_state)
            cost_increment = energy_difference_kwh * price * price_to_kwh
            self._cumulative_cost += cost_increment
            self._cumulative_energy += energy_difference_kwh
            self._state = self._cumulative_cost
            self._last_energy_reading = current_energy
            _LOGGER.debug(
                f"Energy cost incremented by {cost_increment} on top of {self._cumulative_cost}, total cost now {self._state} EUR"
            )

            self._async_publish_state()

        except Exception as e:
            _LOGGER.error("Failed to update energy costs due to an error: %s", str(e))

    @callback
    def async_reset(self, *args):
        """Reset cost totals, preserving energy baseline from the current sensor state.

        Reading the current energy value before the base class clears
        _last_energy_reading ensures that cumulative sensors (which never reset)
        keep a correct baseline so the next delta is counted rather than swallowed.
        For daily-resetting sensors that are already at 0 when the cost resets, the
        baseline is set to 0 here; if they reset slightly after the cost reset the
        existing current_energy == 0 guard in _async_update_energy_event handles it.
        """
        # Snapshot the current reading before the base class wipes _last_energy_reading.
        current_energy: float | None = None
        if self.hass:
            current_state = self.hass.states.get(self._energy_sensor_id)
            current_energy = _state_to_float(current_state)

        super().async_reset(*args)

        # Restore the baseline so cumulative sensors produce a correct first delta.
        # If the sensor was unavailable, leave _last_energy_reading as None
        # (base class fallback: first event after reset will initialise the baseline).
        if current_energy is not None:
            self._last_energy_reading = current_energy


# -----------------------------------------------------------------------------------------------
class PowerCostSensor(BaseUtilitySensor, RestoreEntity):
    """Sensor that calculates cumulative energy costs over set intervals and resets accordingly."""

    def __init__(
        self,
        hass: HomeAssistant,
        real_time_cost_sensor: RealTimeCostSensor,
        interval: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(hass, interval)
        self._real_time_cost_sensor = real_time_cost_sensor
        self._last_cost_rate: Decimal | None = None
        self._source_entity_id = real_time_cost_sensor._power_sensor_id
        self._price_entity_id = real_time_cost_sensor._electricity_price_sensor_id
        # Power cost follows the same source device as realtime cost
        self.device_entry = real_time_cost_sensor.device_entry
        self._config_entry = real_time_cost_sensor._config_entry
        self._device_name = real_time_cost_sensor._device_name
        self._attr_has_entity_name = real_time_cost_sensor.has_entity_name is True
        base_name = real_time_cost_sensor.name.removesuffix(
            "Real Time Energy Cost"
        ).strip()
        self._name = _cost_name(
            base_name, f"{interval_display_name(interval)} Energy Cost"
        )

    async def async_added_to_hass(self):
        """Restore state and set up updates when added to Home Assistant."""
        await super().async_added_to_hass()
        # Restore state if available
        self._unit_of_measurement = get_currency(self.hass)
        last_state = await self.async_get_last_state()

        if last_state and last_state.state not in ("unknown", "unavailable"):
            try:
                self._state = Decimal(last_state.state)
                if last_state.attributes.get("last_reset") is not None:
                    self._last_reset = last_state.attributes.get("last_reset")
            except InvalidOperation:
                _LOGGER.error(
                    "Invalid state value for restoration: %s", last_state.state
                )

        # Prefer the total saved alongside the state: the published state can
        # be behind the counted cost (see extra_restore_state_data). Data saved
        # by older versions has no such total and keeps the state above.
        if (last_extra := await self.async_get_last_extra_data()) is not None:
            accrued = last_extra.as_dict().get(ACCRUED_COST)
            if accrued is not None:
                try:
                    self._state = Decimal(accrued)
                except InvalidOperation:
                    _LOGGER.error("Invalid saved cost for restoration: %s", accrued)

        current_rate_state = self.hass.states.get(self._real_time_cost_sensor.entity_id)
        if current_rate_state and current_rate_state.state not in (
            "unknown",
            "unavailable",
        ):
            try:
                self._last_cost_rate = Decimal(current_rate_state.state)
            except InvalidOperation:
                _LOGGER.error(
                    "Invalid realtime cost value for baseline: %s",
                    current_rate_state.state,
                )

        self._last_update = now()

        self.schedule_next_reset()
        _LOGGER.debug(
            "Registering state change event for: %s",
            self._real_time_cost_sensor.entity_id,
        )

        try:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass,
                    [self._real_time_cost_sensor.entity_id],
                    self._handle_real_time_cost_update,
                )
            )
        except Exception as e:
            _LOGGER.error("Failed to track state change: %s", str(e))

    @callback
    def _handle_real_time_cost_update(self, event: Event):
        """Update cumulative cost based on the real-time cost sensor updates."""
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if new_state is None or new_state.state in ("unknown", "unavailable"):
            _LOGGER.debug("Skipping update due to unavailable state")
            return

        try:
            current_cost = Decimal(new_state.state)
            previous_cost = self._last_cost_rate

            if old_state is not None and old_state.state not in (
                "unknown",
                "unavailable",
            ):
                previous_cost = Decimal(old_state.state)

            if self._last_update is None or previous_cost is None:
                self._last_cost_rate = current_cost
                self._last_update = now()
                return

            _LOGGER.debug(
                "Current cost retrieved from state: %s", current_cost
            )  # Log current cost

            time_difference = now() - self._last_update
            if time_difference.total_seconds() <= 0:
                self._last_update = now()
                return
            hours_passed = Decimal(time_difference.total_seconds()) / Decimal(
                3600
            )  # Convert time difference to hours as Decimal
            _LOGGER.debug(
                "Time difference calculated as: %s, which is %s hours",
                time_difference,
                hours_passed,
            )  # Log time difference in hours

            # Quantize the accumulated total, never the increment: a small load
            # produces increments below 0.0001 that would each round to zero and
            # be lost entirely (#237).
            self._state = (self._state + previous_cost * hours_passed).quantize(
                ACCUMULATED_COST_PRECISION
            )
            self._last_cost_rate = current_cost
            self._last_update = now()
            self._async_publish_state()
            _LOGGER.debug(
                "Updated state to: %s using previous cost: %s over %s hours",
                self._state,
                previous_cost,
                hours_passed,
            )
        except (InvalidOperation, TypeError) as e:
            _LOGGER.error("Error updating cumulative cost: %s", str(e))

    @callback
    def async_reset(self, *args):
        """Reset the total, first booking the cost accrued since the last update.

        The cost is only integrated when the real-time rate changes, so the
        time between the last change and the reset would otherwise be lost.
        The rate is kept so integration continues after the reset.
        """
        rate = self._last_cost_rate
        self._state = self._accrued_cost()

        # The base reset publishes this closing value before zeroing.
        super().async_reset(*args)
        self._last_cost_rate = rate

    def _accrued_cost(self) -> Decimal:
        """Return the total including the cost at the current rate since then.

        The cost is only integrated when the real-time rate changes, so the
        time since the last change is not in the total yet.
        """
        total = self._state
        if self._last_cost_rate is not None and self._last_update is not None:
            elapsed = (now() - self._last_update).total_seconds()
            if elapsed > 0:
                total = (
                    total + self._last_cost_rate * Decimal(elapsed) / Decimal(3600)
                ).quantize(ACCUMULATED_COST_PRECISION)
        return total

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """Save the cost counted so far, not just the last published value.

        Home Assistant restores the published state after a restart or reload,
        and that can be up to PUBLISH_INTERVAL behind (#242), with the cost
        since the last rate change not added yet. Saving the full total keeps
        both. It is read when the state is saved, so it is always current.
        """
        return RestoredExtraData({ACCRUED_COST: str(self._accrued_cost())})

    @property
    def unique_id(self):
        """Return a unique identifier for this sensor."""
        return get_interval_cost_unique_id(
            self._real_time_cost_sensor._config_entry.entry_id,
            self._interval,
        )

    @property
    def device_info(self):
        """Fallback device info when source sensor has no device."""
        return _fallback_device_info(
            self._config_entry, self._device_name, self.device_entry
        )

    @property
    def state_class(self):
        """Return the state class of this device, from SensorStateClass."""
        return SensorStateClass.TOTAL

    @property
    def should_poll(self):
        """No need to poll. Will be updated by RealTimeCostSensor."""
        return False
