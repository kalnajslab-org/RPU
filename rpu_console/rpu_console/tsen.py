"""TSEN calibration: raw counts -> air temperature, pressure and sensor temperature.

Ported from KalCloud datapipe/datapipe/tsen.py and tsen_apply.py (calibration
maths, wire-name mapping, RPU count unpacking, plausibility limits). Calibration
files use the same TOML format KalCloud's import_tsen_cal.py writes, so a file
from there can be dropped into USER_CAL_DIR unchanged.

    AIR THERMISTOR      airt (12-bit count)
        R = k * (counts - a) / (b - counts)
        T = 1/(sh_a*ln(R)^3 + sh_b*ln(R)^2 + sh_c*ln(R) + sh_d) - 273.15

    PRESSURE SENSOR (MS58xx), D1 = pressure count, D2 = temperature count
        dT   = D2 - C5 * 2^8
        OFF  = C2 * 2^16 + C4*dT / 2^7
        SENS = C1 * 2^15 + C3*dT / 2^8
        TEMP = 2000 + dT*C6 / 2^23                  [hundredths of degC]
        P    = (D1*SENS / 2^21 - OFF) / 2^15        [hundredths of mbar]

The wire names are reversed: `ptemp` carries D1 (the PRESSURE count) and `pres`
carries D2 (the sensor's TEMPERATURE count). See KalCloud tsen.py for the
evidence (RATS-05 board B10 vs RS41; RPU board B08 at sea level).
"""

import math
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

BUNDLED_CAL_DIR = Path(__file__).resolve().parent / "resources" / "tsen"
USER_CAL_DIR = Path.home() / ".rpu_console" / "tsen"

THERMISTOR_KEYS = ("a", "b", "k", "sh_a", "sh_b", "sh_c", "sh_d")
PRESSURE_KEYS = ("c1", "c2", "c3", "c4", "c5", "c6")

# Calibrated value keys shown in the panel.
AIR_T = "tsen_cal_air_t"
PRES = "tsen_cal_pres"
SENSOR_T = "tsen_cal_sensor_t"
CAL_KEYS = (AIR_T, PRES, SENSOR_T)

# Physically possible ranges; a value outside is blanked (per channel), as in
# KalCloud tsen_apply.PLAUSIBLE_RANGES.
PLAUSIBLE_RANGES = {
    AIR_T: (-100.0, 60.0),
    SENSOR_T: (-100.0, 60.0),
    PRES: (0.0, 1100.0),
}

# Packed RPU telemetry values never exceed this (24-bit counts >> 8).
PACKED_MAX = 0xFFFF


# --- second-order temperature compensation (part-number specific) -----------

def _second_order_ms5611(d_t, temp, off, sens):
    t2 = off2 = sens2 = 0.0
    if temp < 2000:
        t2 = d_t * d_t / 2**31
        off2 = 5 * (temp - 2000) ** 2 / 2
        sens2 = 5 * (temp - 2000) ** 2 / 4
        if temp < -1500:
            off2 += 7 * (temp + 1500) ** 2
            sens2 += 11 * (temp + 1500) ** 2 / 2
    return temp - t2, off - off2, sens - sens2


def _second_order_ms5803_01ba(d_t, temp, off, sens):
    t2 = off2 = sens2 = 0.0
    if temp < 2000:
        t2 = d_t * d_t / 2**31
        off2 = 3 * (temp - 2000) ** 2
        sens2 = 7 * (temp - 2000) ** 2 / 8
        if temp < -1500:
            sens2 += 2 * (temp + 1500) ** 2
    elif temp >= 4500:
        sens2 = -((temp - 4500) ** 2) / 8
    return temp - t2, off - off2, sens - sens2


SECOND_ORDER = {
    "MS5611": _second_order_ms5611,
    "MS5611-01BA": _second_order_ms5611,
    "MS5803-01BA": _second_order_ms5803_01ba,
}


# --- maths ------------------------------------------------------------------

def air_temperature(counts, cal):
    """Thermistor count -> air temperature in degC, or None."""
    t = cal["air_thermistor"]
    denominator = t["b"] - counts
    if denominator == 0:
        return None
    r = t["k"] * (counts - t["a"]) / denominator
    if r <= 0:
        return None
    ln_r = math.log(r)
    d = t["sh_a"] * ln_r**3 + t["sh_b"] * ln_r**2 + t["sh_c"] * ln_r + t["sh_d"]
    if d == 0:
        return None
    return 1.0 / d - 273.15


def uses_second_order(cal):
    return cal["pressure_sensor"].get("second_order", True)


def pressure_and_temperature(d1, d2, cal):
    """(D1 pressure count, D2 temperature count) -> (sensor degC, hPa)."""
    p = cal["pressure_sensor"]
    d_t = d2 - p["c5"] * 2**8
    temp = 2000 + d_t * p["c6"] / 2**23
    off = p["c2"] * 2**16 + (p["c4"] * d_t) / 2**7
    sens = p["c1"] * 2**15 + (p["c3"] * d_t) / 2**8
    if uses_second_order(cal):
        temp, off, sens = SECOND_ORDER[p["model"]](d_t, temp, off, sens)
    pressure = (d1 * sens / 2**21 - off) / 2**15
    return temp / 100.0, pressure / 100.0


def calibrate(airt, ptemp, pres, cal):
    """Raw counts as named on the wire -> {AIR_T, PRES, SENSOR_T}.

    `ptemp` is D1 and `pres` is D2 (the names are reversed, see module doc).
    A zero count means "no reading"; it and implausible results come back None.
    """
    out = dict.fromkeys(CAL_KEYS)
    if airt:
        out[AIR_T] = air_temperature(airt, cal)
    if ptemp and pres:
        out[SENSOR_T], out[PRES] = pressure_and_temperature(d1=ptemp, d2=pres, cal=cal)
    for key, (low, high) in PLAUSIBLE_RANGES.items():
        v = out[key]
        if v is not None and not (math.isfinite(v) and low <= v <= high):
            out[key] = None
    return out


def unpack_rpu_counts(ptemp, pres):
    """The RPU JSON record carries the 24-bit counts >> 8; restore the magnitude.

    The low 8 bits are lost. Counts already above 16 bits pass through unchanged.
    """
    if ptemp > PACKED_MAX or pres > PACKED_MAX:
        return ptemp, pres
    return ptemp * 256, pres * 256


# --- calibration files ------------------------------------------------------

def validate(cal, source="<config>"):
    """Raise ValueError if a calibration is incomplete or unusable."""
    for section, keys in (("air_thermistor", THERMISTOR_KEYS),
                          ("pressure_sensor", PRESSURE_KEYS)):
        block = cal.get(section)
        if not isinstance(block, dict):
            raise ValueError(f"{source}: missing [{section}]")
        for key in keys:
            if not isinstance(block.get(key), (int, float)):
                raise ValueError(f"{source}: [{section}] {key} missing or not a number")
    model = cal["pressure_sensor"].get("model")
    if not model:
        raise ValueError(f"{source}: [pressure_sensor] model missing")
    if uses_second_order(cal) and model not in SECOND_ORDER:
        raise ValueError(
            f"{source}: no second-order compensation known for {model!r}; "
            f"set second_order = false or use one of {', '.join(sorted(SECOND_ORDER))}")
    return cal


def load_calibrations(dirs=(BUNDLED_CAL_DIR, USER_CAL_DIR)):
    """Return ({sensor_id: cal}, [error messages]). Later dirs override earlier ones."""
    cals, errors = {}, []
    for d in dirs:
        d = Path(d)
        if not d.is_dir():
            continue
        for path in sorted(d.glob("*.toml")):
            try:
                with path.open("rb") as f:
                    cal = validate(tomllib.load(f), path.name)
            except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
                errors.append(f"{path}: {e}")
                continue
            cals[str(cal.get("sensor_id") or path.stem)] = cal
    return cals, errors


class TsenCalibrator:
    """Turns parsed console fields into calibrated TSEN values.

    The `TSEN:` text line carries the full 24-bit counts and is preferred. The
    JSON record's packed counts are used only when no TSEN line has been seen
    for `fallback_s` seconds.
    """

    def __init__(self, cal=None, fallback_s=5.0):
        self.cal = cal
        self.fallback_s = fallback_s
        self._line_t = None

    def set_calibration(self, cal):
        self.cal = cal

    def process(self, fields, now):
        """Return {calibrated key: value} for these fields, or {}."""
        if self.cal is None:
            return {}
        if "tsen.ptemp_raw" in fields:
            self._line_t = now
            counts = (fields.get("tsen.airt_raw"), fields.get("tsen.ptemp_raw"),
                      fields.get("tsen.pres_raw"))
        elif "tsen_ptemp" in fields and (self._line_t is None or now - self._line_t > self.fallback_s):
            ptemp, pres = unpack_rpu_counts(fields.get("tsen_ptemp") or 0, fields.get("tsen_pres") or 0)
            counts = (fields.get("tsen_airt"), ptemp, pres)
        else:
            return {}
        if not all(isinstance(c, (int, float)) for c in counts):
            return {}
        return calibrate(*counts, self.cal)
