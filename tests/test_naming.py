import datetime

from s2database.naming import parse_s2_safe_name


def test_parse_l2a():
    f = parse_s2_safe_name(
        "S2C_MSIL2A_20241105T100109_N0511_R122_T32PKU_20241105T124136"
    )
    assert f["platform"] == "S2C"
    assert f["level"] == "L2A"
    assert f["relative_orbit"] == 122
    assert f["sensing_time"] == datetime.datetime(
        2024, 11, 5, 10, 1, 9, tzinfo=datetime.UTC
    )


def test_parse_rejects_other_names():
    assert parse_s2_safe_name(None) is None
    assert parse_s2_safe_name("S2A_OPER_PRD_MSIL1C_PDMC_20160101.SAFE") is None
