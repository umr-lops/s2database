"""Parse Sentinel-2 SAFE product names."""

import datetime
import re

# e.g. S2A_MSIL1C_20250115T102351_N0511_R065_T32UNV_20250115T110920.SAFE
S2_SAFE_RE = re.compile(
    r"^(?P<platform>S2[ABCD])_MSI(?P<level>L1C|L2A)_(?P<sensing>\d{8}T\d{6})"
    r"_N(?P<baseline>\d{4})_R(?P<relative_orbit>\d{3})_T(?P<tile>\d{2}[A-Z]{3})"
    r"_(?P<discriminator>\d{8}T\d{6})(?:\.SAFE)?$"
)


def parse_s2_safe_name(name: str) -> dict | None:
    """
    Split a Sentinel-2 L1C or L2A SAFE name into its fields.

    Args:
        name: Product name, with or without the .SAFE suffix.

    Returns:
        dict or None: platform, level, sensing_time (UTC datetime), baseline
            (e.g. "05.11"), relative_orbit (int), tile, product_discriminator
            (UTC datetime). None if the name does not follow the S2 MSI naming.

    Examples:
        >>> fields = parse_s2_safe_name(
        ...     "S2A_MSIL1C_20250115T102351_N0511_R065_T32UNV_20250115T110920.SAFE"
        ... )
        >>> fields["platform"], fields["level"], fields["tile"], fields["baseline"]
        ('S2A', 'L1C', '32UNV', '05.11')
        >>> parse_s2_safe_name("S1A_IW_GRDH_1SDV_foo.SAFE") is None
        True
    """
    match = S2_SAFE_RE.match(name or "")
    if match is None:
        return None

    def to_dt(token):
        return datetime.datetime.strptime(token, "%Y%m%dT%H%M%S").replace(
            tzinfo=datetime.UTC
        )

    baseline = match.group("baseline")
    return {
        "platform": match.group("platform"),
        "level": match.group("level"),
        "sensing_time": to_dt(match.group("sensing")),
        "baseline": f"{baseline[:2]}.{baseline[2:]}",
        "relative_orbit": int(match.group("relative_orbit")),
        "tile": match.group("tile"),
        "product_discriminator": to_dt(match.group("discriminator")),
    }
