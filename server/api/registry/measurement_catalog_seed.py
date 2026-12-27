"""Names, units and descriptions for the Meshtastic Telemetry variants and fields.

For now, manually generated...
"""
import re

from mesh_things.units import OTHER, PHYSICAL_PROPERTY, RATIO, quantity_kind_for

# payload_kind -> (description, default reading interval in seconds). The description names the
# Telemetry module setting that turns the variant on; the interval is the firmware default
# (https://meshtastic.org/docs/configuration/module/telemetry), None where the firmware has none.
VARIANT_SEED: dict[str, tuple[str, int | None]] = {
    "telemetry:device_metrics": (
        "Battery, voltage, channel utilization and airtime. Every node sends them "
        "(telemetry.device_update_interval).",
        1800,
    ),
    "telemetry:environment_metrics": (
        "Temperature, humidity, pressure, light, wind and other I2C environment sensors "
        "(telemetry.environment_measurement_enabled).",
        1800,
    ),
    "telemetry:air_quality_metrics": (
        "Particulate matter, CO2, VOC and NOx from an air quality sensor (telemetry.air_quality_enabled).",
        1800,
    ),
    "telemetry:power_metrics": (
        "Voltage and current of up to 8 channels from an INA power sensor (telemetry.power_measurement_enabled).",
        1800,
    ),
    "telemetry:health_metrics": (
        "Heart rate, SpO2 and body temperature (telemetry.health_measurement_enabled, "
        "on firmware built with health telemetry).",
        1800,
    ),
    "telemetry:local_stats": ("The node's own radio and packet counters.", None),
    "telemetry:host_metrics": ("Memory, disk and load of the Linux host running meshtasticd.", None),
    "telemetry:traffic_management_stats": (
        "Counters of the firmware's traffic management: deduplication, cache hits and rate limits.",
        None,
    ),
    "telemetry:soil_water_metrics": (
        "Soil and water chemistry: pH, conductivity, nutrients, dissolved oxygen.",
        None,
    ),
}


def variant_name(message_name: str) -> str:
    """Meshtastic's name for a variant, from its protobuf message: AirQualityMetrics -> Air Quality Metrics."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", message_name)


# (payload_kind, field_name) -> (native_unit, description)
MEASUREMENT_TYPE_SEED: dict[tuple[str, str], tuple[str | None, str]] = {
    # telemetry:device_metrics
    ("telemetry:device_metrics", "battery_level"): ("%", "0-100 (>100 means powered)"),
    ("telemetry:device_metrics", "voltage"): ("V", "Voltage measured"),
    ("telemetry:device_metrics", "channel_utilization"): (
        "%", "Utilization for the current channel, including well formed TX, RX and malformed RX (aka noise)"
    ),
    ("telemetry:device_metrics", "air_util_tx"): (
        "%", "Percent of airtime for transmission used within the last hour"
    ),
    ("telemetry:device_metrics", "uptime_seconds"): (
        "s", "How long the device has been running since the last reboot (in seconds)"
    ),
    # telemetry:environment_metrics
    ("telemetry:environment_metrics", "temperature"): ("degC", "Temperature measured"),
    ("telemetry:environment_metrics", "relative_humidity"): ("%", "Relative humidity percent measured"),
    ("telemetry:environment_metrics", "barometric_pressure"): ("hPa", "Barometric pressure in hPA measured"),
    ("telemetry:environment_metrics", "gas_resistance"): ("MOhm", "Gas resistance in MOhm measured"),
    ("telemetry:environment_metrics", "voltage"): (
        "V", "Voltage measured (to be deprecated in favor of PowerMetrics)"
    ),
    ("telemetry:environment_metrics", "current"): (
        "A", "Current measured (to be deprecated in favor of PowerMetrics)"
    ),
    ("telemetry:environment_metrics", "iaq"): (
        None, "Relative scale IAQ value as measured by Bosch BME680, 0-500"
    ),
    ("telemetry:environment_metrics", "distance"): (
        "mm", "RCWL9620 Doppler Radar Distance Sensor, float value in mm"
    ),
    ("telemetry:environment_metrics", "lux"): ("lux", "VEML7700 high accuracy ambient light (Lux)"),
    ("telemetry:environment_metrics", "white_lux"): (
        "lux", "VEML7700 high accuracy white light (irradiance), not calibrated"
    ),
    ("telemetry:environment_metrics", "ir_lux"): ("lux", "Infrared lux"),
    ("telemetry:environment_metrics", "uv_lux"): ("lux", "Ultraviolet lux"),
    ("telemetry:environment_metrics", "wind_direction"): (
        "deg", "Wind direction in degrees, 0=North, 90=East, etc"
    ),
    ("telemetry:environment_metrics", "wind_speed"): ("m/s", "Wind speed in m/s"),
    ("telemetry:environment_metrics", "weight"): ("kg", "Weight in KG"),
    ("telemetry:environment_metrics", "wind_gust"): ("m/s", "Wind gust in m/s"),
    ("telemetry:environment_metrics", "wind_lull"): ("m/s", "Wind lull in m/s"),
    ("telemetry:environment_metrics", "radiation"): ("uR/h", "Radiation in microR/h"),
    ("telemetry:environment_metrics", "rainfall_1h"): ("mm", "Rainfall in the last hour in mm"),
    ("telemetry:environment_metrics", "rainfall_24h"): ("mm", "Rainfall in the last 24 hours in mm"),
    ("telemetry:environment_metrics", "soil_moisture"): ("%", "Soil moisture measured (percent, 1-100)"),
    ("telemetry:environment_metrics", "soil_temperature"): ("degC", "Soil temperature measured"),
    # Added in protocol 2.8
    **{
        ("telemetry:environment_metrics", f"adc_voltage_ch{n}"): ("V", f"Multi-channel ADC voltage, channel {n}")
        for n in range(8)
    },
    **{
        ("telemetry:environment_metrics", f"one_wire_temperature_ch{n}"): (
            "degC", f"Multi-channel one-wire temperature, channel {n}"
        )
        for n in range(8)
    },
    ("telemetry:environment_metrics", "lightning_strike_count_1h"): (
        "count", "Lightning strikes detected in the last hour"
    ),
    ("telemetry:environment_metrics", "lightning_distance_km"): (
        "km", "Estimated distance to the leading edge of the storm"
    ),
    ("telemetry:air_quality_metrics", "pm_status_flags"): (
        None, "Particulate sensor status bits, set by the SEN6X family (added in protocol 2.8)"
    ),
    # telemetry:soil_water_metrics, added in protocol 2.8
    ("telemetry:soil_water_metrics", "soil_ph"): ("pH", "Soil pH, 0-14"),
    ("telemetry:soil_water_metrics", "ph"): ("pH", "pH of water or another solution, 0-14"),
    ("telemetry:soil_water_metrics", "electrical_conductivity"): ("mS/cm", "Electrical conductivity"),
    ("telemetry:soil_water_metrics", "salinity"): ("mg/L", "Salinity"),
    ("telemetry:soil_water_metrics", "nitrogen"): ("mg/kg", "Nitrogen concentration"),
    ("telemetry:soil_water_metrics", "phosphorus"): ("mg/kg", "Phosphorus concentration"),
    ("telemetry:soil_water_metrics", "potassium"): ("mg/kg", "Potassium concentration"),
    ("telemetry:soil_water_metrics", "dissolved_oxygen"): ("mg/L", "Dissolved oxygen"),
    ("telemetry:soil_water_metrics", "orp"): ("mV", "Oxidation-reduction potential (ORP)"),
    ("telemetry:soil_water_metrics", "chemical_oxygen_demand"): ("mg/L", "Chemical oxygen demand"),
    ("telemetry:soil_water_metrics", "turbidity"): ("NTU", "Turbidity"),
    ("telemetry:soil_water_metrics", "nitrate"): ("ppm", "Nitrate concentration"),
    ("telemetry:soil_water_metrics", "ammonium"): ("ppm", "Ammonium concentration"),
    ("telemetry:soil_water_metrics", "biochemical_oxygen_demand"): ("mg/L", "Biochemical oxygen demand"),
    ("telemetry:soil_water_metrics", "solar_irradiance"): (
        "W/m2", "Solar irradiance (distinct from the radiation field's uR/h)"
    ),
    # telemetry:power_metrics - 8 channel pairs
    **{
        ("telemetry:power_metrics", f"ch{n}_{quantity}"): (unit, f"{label} (Ch{n})")
        for n in range(1, 9)
        for quantity, unit, label in (("voltage", "V", "Voltage"), ("current", "A", "Current"))
    },
    # telemetry:air_quality_metrics
    ("telemetry:air_quality_metrics", "pm10_standard"): ("ug/m3", "Concentration Units Standard PM1.0"),
    ("telemetry:air_quality_metrics", "pm25_standard"): ("ug/m3", "Concentration Units Standard PM2.5"),
    ("telemetry:air_quality_metrics", "pm100_standard"): ("ug/m3", "Concentration Units Standard PM10.0"),
    ("telemetry:air_quality_metrics", "pm10_environmental"): (
        "ug/m3", "Concentration Units Environmental PM1.0"
    ),
    ("telemetry:air_quality_metrics", "pm25_environmental"): (
        "ug/m3", "Concentration Units Environmental PM2.5"
    ),
    ("telemetry:air_quality_metrics", "pm100_environmental"): (
        "ug/m3", "Concentration Units Environmental PM10.0"
    ),
    ("telemetry:air_quality_metrics", "particles_03um"): ("#/0.1L", "0.3um Particle Count in #/0.1l"),
    ("telemetry:air_quality_metrics", "particles_05um"): ("#/0.1L", "0.5um Particle Count in #/0.1l"),
    ("telemetry:air_quality_metrics", "particles_10um"): ("#/0.1L", "1.0um Particle Count in #/0.1l"),
    ("telemetry:air_quality_metrics", "particles_25um"): ("#/0.1L", "2.5um Particle Count in #/0.1l"),
    ("telemetry:air_quality_metrics", "particles_50um"): ("#/0.1L", "5.0um Particle Count in #/0.1l"),
    ("telemetry:air_quality_metrics", "particles_100um"): ("#/0.1L", "10.0um Particle Count in #/0.1l"),
    ("telemetry:air_quality_metrics", "co2"): ("ppm", "CO2 concentration in ppm"),
    ("telemetry:air_quality_metrics", "co2_temperature"): ("degC", "CO2 sensor temperature in degC"),
    ("telemetry:air_quality_metrics", "co2_humidity"): ("%", "CO2 sensor relative humidity in %"),
    ("telemetry:air_quality_metrics", "form_formaldehyde"): (
        "ppb", "Formaldehyde sensor formaldehyde concentration in ppb"
    ),
    ("telemetry:air_quality_metrics", "form_humidity"): ("%", "Formaldehyde sensor relative humidity in %RH"),
    ("telemetry:air_quality_metrics", "form_temperature"): (
        "degC", "Formaldehyde sensor temperature in degrees Celsius"
    ),
    ("telemetry:air_quality_metrics", "pm40_standard"): ("ug/m3", "Concentration Units Standard PM4.0"),
    ("telemetry:air_quality_metrics", "particles_40um"): ("#/0.1L", "4.0um Particle Count in #/0.1l"),
    ("telemetry:air_quality_metrics", "pm_temperature"): (None, "PM Sensor Temperature"),
    ("telemetry:air_quality_metrics", "pm_humidity"): (None, "PM Sensor humidity"),
    ("telemetry:air_quality_metrics", "pm_voc_idx"): (None, "PM Sensor VOC Index"),
    ("telemetry:air_quality_metrics", "pm_nox_idx"): (None, "PM Sensor NOx Index"),
    ("telemetry:air_quality_metrics", "particles_tps"): ("um", "Typical Particle Size in um"),
    # telemetry:local_stats
    ("telemetry:local_stats", "uptime_seconds"): (
        "s", "How long the device has been running since the last reboot (in seconds)"
    ),
    ("telemetry:local_stats", "channel_utilization"): ("%", "Utilization for the current channel"),
    ("telemetry:local_stats", "air_util_tx"): (
        "%", "Percent of airtime for transmission used within the last hour"
    ),
    ("telemetry:local_stats", "num_packets_tx"): ("count", "Number of packets sent"),
    ("telemetry:local_stats", "num_packets_rx"): ("count", "Number of packets received (both good and bad)"),
    ("telemetry:local_stats", "num_packets_rx_bad"): (
        "count", "Number of packets received that are malformed or violate the protocol"
    ),
    ("telemetry:local_stats", "num_online_nodes"): ("count", "Number of nodes online (in the past 2 hours)"),
    ("telemetry:local_stats", "num_total_nodes"): ("count", "Number of nodes total"),
    ("telemetry:local_stats", "num_rx_dupe"): ("count", "Number of received packets that were duplicates"),
    ("telemetry:local_stats", "num_tx_relay"): (
        "count", "Number of packets we transmitted that were a relay for others"
    ),
    ("telemetry:local_stats", "num_tx_relay_canceled"): (
        "count", "Number of times we canceled a packet to be relayed"
    ),
    ("telemetry:local_stats", "heap_total_bytes"): ("bytes", "Number of bytes used in the heap"),
    ("telemetry:local_stats", "heap_free_bytes"): ("bytes", "Number of bytes free in the heap"),
    ("telemetry:local_stats", "num_tx_dropped"): (
        "count", "Number of packets that were dropped because the transmit queue was full"
    ),
    ("telemetry:local_stats", "noise_floor"): ("dBm", "Noise floor value measured in dBm"),
    # telemetry:traffic_management_stats
    ("telemetry:traffic_management_stats", "packets_inspected"): ("count", "Packets inspected"),
    ("telemetry:traffic_management_stats", "position_dedup_drops"): ("count", "Position dedup drops"),
    ("telemetry:traffic_management_stats", "nodeinfo_cache_hits"): ("count", "NodeInfo cache hits"),
    ("telemetry:traffic_management_stats", "rate_limit_drops"): ("count", "Rate limit drops"),
    ("telemetry:traffic_management_stats", "unknown_packet_drops"): ("count", "Unknown packet drops"),
    ("telemetry:traffic_management_stats", "hop_exhausted_packets"): ("count", "Hop exhausted packets"),
    ("telemetry:traffic_management_stats", "router_hops_preserved"): ("count", "Router hops preserved"),
    # telemetry:health_metrics
    ("telemetry:health_metrics", "heart_bpm"): ("bpm", "Heart rate (beats per minute)"),
    ("telemetry:health_metrics", "spO2"): ("%", "SpO2 (blood oxygen saturation) level"),
    ("telemetry:health_metrics", "temperature"): ("degC", "Body temperature in degrees Celsius"),
    # telemetry:host_metrics
    ("telemetry:host_metrics", "uptime_seconds"): ("s", "Host system uptime"),
    ("telemetry:host_metrics", "freemem_bytes"): ("bytes", "Host system free memory"),
    ("telemetry:host_metrics", "diskfree1_bytes"): ("bytes", "Host system disk space free for /"),
    ("telemetry:host_metrics", "diskfree2_bytes"): ("bytes", "Secondary system disk space free"),
    ("telemetry:host_metrics", "diskfree3_bytes"): ("bytes", "Tertiary disk space free"),
    ("telemetry:host_metrics", "load1"): ("1/100", "Host system one minute load in 1/100ths"),
    ("telemetry:host_metrics", "load5"): ("1/100", "Host system five minute load in 1/100ths"),
    ("telemetry:host_metrics", "load15"): ("1/100", "Host system fifteen minute load in 1/100ths"),
}


# Index and scale values with no unit to derive the kind from.
QUANTITY_KIND_WITHOUT_UNIT: dict[tuple[str, str], str] = {
    ("telemetry:environment_metrics", "iaq"): OTHER,
    ("telemetry:air_quality_metrics", "pm_status_flags"): OTHER,
    ("telemetry:air_quality_metrics", "pm_temperature"): PHYSICAL_PROPERTY,
    ("telemetry:air_quality_metrics", "pm_humidity"): RATIO,
    ("telemetry:air_quality_metrics", "pm_voc_idx"): OTHER,
    ("telemetry:air_quality_metrics", "pm_nox_idx"): OTHER,
}


# Field name tokens that do not read as plain words. None drops one the unit already says.
_TOKENS: dict[str, str | None] = {
    "adc": "ADC", "co2": "CO2", "iaq": "IAQ", "ir": "IR", "uv": "UV", "voc": "VOC", "nox": "NOx",
    "orp": "ORP", "ph": "pH", "spo2": "SpO2", "tx": "TX", "rx": "RX", "pm": "PM", "nodeinfo": "NodeInfo",
    "util": "utilization", "idx": "index", "dupe": "duplicates", "tps": "typical size",
    "form": "formaldehyde sensor", "freemem": "free memory",
    "num": None, "seconds": None, "bytes": None, "km": None,
}
_TOKEN_PATTERNS = (
    (re.compile(r"pm(\d+)"), lambda m: f"PM{int(m[1]) / 10:.1f}"),  # pm25 -> PM2.5
    (re.compile(r"(\d+)um"), lambda m: f"{int(m[1]) / 10:.1f} µm"),  # 03um -> 0.3 µm
    (re.compile(r"ch(\d)"), lambda m: f"Ch{m[1]}"),
    (re.compile(r"(\d+)h"), lambda m: f"{m[1]} h"),
    (re.compile(r"load(\d+)"), lambda m: f"load {m[1]} min"),
    (re.compile(r"diskfree(\d)"), lambda m: f"disk free {m[1]}"),
)
_DISPLAY_NAMES = {"heart_bpm": "Heart rate", "form_formaldehyde": "Formaldehyde"}


def _word(token: str) -> str | None:
    for pattern, render in _TOKEN_PATTERNS:
        if match := pattern.fullmatch(token):
            return render(match)
    return _TOKENS.get(token, token)


def display_name_for(field_name: str) -> str:
    """A sentence-case label for a protobuf field: pm25_standard -> PM2.5 standard."""
    if field_name in _DISPLAY_NAMES:
        return _DISPLAY_NAMES[field_name]
    words = [word for word in map(_word, field_name.lower().split("_")) if word] or [field_name]
    if words[0].islower():
        words[0] = words[0][0].upper() + words[0][1:]
    return " ".join(words)


def defaults_for(payload_kind: str, field_name: str) -> dict:
    """Curated column values for one catalog row, all but display_name None for an unknown field."""
    native_unit, description = MEASUREMENT_TYPE_SEED.get((payload_kind, field_name), (None, None))
    return {
        "display_name": display_name_for(field_name),
        "native_unit": native_unit,
        "quantity_kind": quantity_kind_for(native_unit)
        or QUANTITY_KIND_WITHOUT_UNIT.get((payload_kind, field_name)),
        "description": description,
    }
