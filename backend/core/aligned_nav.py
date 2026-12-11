"""按共同日期对齐多资产净值。"""
import math


def align_nav_histories(histories, codes, *, through=None, min_points=20):
    if not codes or len(set(codes)) != len(codes):
        return {}
    records = {}
    for code in codes:
        values = {}
        for day, nav in histories.get(code, []):
            day = str(day)[:10]
            if through is not None and day > str(through)[:10]:
                continue
            if day in values or not math.isfinite(float(nav)) or float(nav) <= 0:
                raise ValueError(f'{code} 净值重复或无效')
            values[day] = float(nav)
        if not values:
            return {}
        records[code] = values
    common = sorted(set.intersection(*(set(values) for values in records.values())))
    if len(common) < min_points:
        return {}
    return {code: [records[code][day] for day in common] for code in codes}
