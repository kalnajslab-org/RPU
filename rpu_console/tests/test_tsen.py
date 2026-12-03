"""Pins the TSEN port against KalCloud datapipe's own reference results."""
import pytest

from rpu_console import tsen
from rpu_console.parser import parse_line

CALS, ERRORS = tsen.load_calibrations()
B08 = CALS["TSEN-RACHUTS-B08"]
B10 = CALS["TSEN-RACHUTS-B10"]
A01 = CALS["CATI-A01"]


def test_bundled_files_load():
    assert not ERRORS
    boards = {f"TSEN-RACHUTS-B{n:02d}" for n in range(1, 20) if n != 11}
    assert boards | {"CATI-A01", "CATI-A02"} <= set(CALS)


def test_spreadsheet_worked_examples():
    # KalCloud tests/test_tsen.py: sheet cell K11, and A01 first-order example.
    assert tsen.air_temperature(3915, A01) == pytest.approx(10.835657473590345, rel=1e-12)
    temp, pres = tsen.pressure_and_temperature(8914738, 8399388, A01)
    assert temp == pytest.approx(19.18421631, abs=1e-8)
    assert pres == pytest.approx(999.0543448, abs=1e-6)


def test_ms5803_01ba_second_order_b10():
    cal = {"pressure_sensor": dict(B10["pressure_sensor"], model="MS5803-01BA", second_order=True)}
    temp, pres = tsen.pressure_and_temperature(8867430, 8552192, cal)
    assert temp == pytest.approx(18.1272082519531, rel=1e-12)
    assert pres == pytest.approx(962.623461361115, rel=1e-12)


@pytest.mark.parametrize("airt, ptemp, pres, want_hpa, want_sensor", [
    (4003, 8892812, 9252272, 1013.391, 42.122),
    (3989, 8922638, 9142528, 1012.102, 38.363),
])
def test_rats05_b10_beside_rs41(airt, ptemp, pres, want_hpa, want_sensor):
    v = tsen.calibrate(airt, ptemp, pres, B10)
    assert v[tsen.PRES] == pytest.approx(want_hpa, abs=2e-3)
    assert v[tsen.SENSOR_T] == pytest.approx(want_sensor, abs=2e-3)


def test_rpu_b08_packed_json_counts():
    ptemp, pres = tsen.unpack_rpu_counts(35190, 32731)
    v = tsen.calibrate(2000, ptemp, pres, B08)
    assert v[tsen.PRES] == pytest.approx(1010.148, abs=2e-3)
    assert v[tsen.SENSOR_T] == pytest.approx(36.260, abs=2e-3)


def test_open_thermistor_blanks_only_air_t():
    v = tsen.calibrate(1, 8922254, 9142930, B10)
    assert v[tsen.AIR_T] is None
    assert abs(v[tsen.PRES] - 1009.97) < 3


def test_zero_counts_are_no_reading():
    assert all(v is None for v in tsen.calibrate(0, 0, 0, B08).values())


def test_calibrator_prefers_tsen_line_over_json():
    c = tsen.TsenCalibrator(B08, fallback_s=5)
    assert c.process({}, 0) == {}
    line = parse_line("TSEN: airt_raw=3504 ptemp_raw=8624312 pres_raw=8805256")
    got = c.process(line, 0.0)
    assert set(got) == set(tsen.CAL_KEYS) and 900 < got[tsen.PRES] < 1100
    record = parse_line('{"tsen_airt":3504,"tsen_pres":34395,"tsen_ptemp":33688}')
    assert c.process(record, 1.0) == {}          # TSEN line seen recently
    assert tsen.PRES in c.process(record, 10.0)  # fallback after the line goes quiet


def test_no_calibration_selected():
    assert tsen.TsenCalibrator(None).process({"tsen.ptemp_raw": 1}, 0) == {}


def test_bad_file_is_reported_not_loaded(tmp_path):
    (tmp_path / "bad.toml").write_text('sensor_id = "X"\n[air_thermistor]\na = 1\n')
    cals, errors = tsen.load_calibrations([tmp_path])
    assert cals == {} and len(errors) == 1


@pytest.mark.parametrize("sensor_id, air_t, temp, pres", [
    # 2021 workbook cached answers (KalCloud tests/test_tsen_import.py):
    # thermistor at 1000 counts -> column L; D1 8867430, D2 8552192 -> M, N.
    ("TSEN-RACHUTS-B01", -74.8078813783593, 36.6300897216797, 1024.22102837531),
    ("TSEN-RACHUTS-B07", -71.8234779760548, 33.61296875, 984.185020334572),
])
def test_b01_b07_match_the_workbook(sensor_id, air_t, temp, pres):
    cal = CALS[sensor_id]
    assert tsen.air_temperature(1000, cal) == pytest.approx(air_t, rel=1e-9)
    got = tsen.pressure_and_temperature(8867430, 8552192, cal)
    assert got == pytest.approx((temp, pres), rel=1e-9)
