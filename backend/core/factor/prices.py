"""Point-in-time price adjustment for factor inputs."""


def adjust_factor_prices(frame):
    frame = frame.copy()
    previous = frame["close"].shift()
    action = (frame["dividend"] != 0) | (frame["split"] != 1)
    if ((frame["dividend"] >= previous) & action).any():
        raise ValueError("分红金额不小于前收盘价，无法计算复权因子")
    ratio = ((previous - frame["dividend"]) / previous / frame["split"]).where(action, 1.0)
    # An action adjusts only earlier observations, and only once it is known.
    price_factor = ratio.shift(-1, fill_value=1.0).iloc[::-1].cumprod().iloc[::-1]
    volume_factor = frame["split"].shift(-1, fill_value=1.0).iloc[::-1].cumprod().iloc[::-1]
    frame[["open", "high", "low", "close"]] = frame[["open", "high", "low", "close"]].mul(price_factor, axis=0)
    frame["volume"] = frame["volume"] * volume_factor
    return frame
