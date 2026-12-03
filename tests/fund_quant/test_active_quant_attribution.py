import json

import numpy as np
import pandas as pd
import pytest

from backend.fund_quant.factors.studies.active_quant_attribution import model_results, quarterly_excess, spreads


def test_holdout_changes_do_not_change_fitted_training_betas():
    rng = np.random.default_rng(825)
    days = pd.bdate_range("2023-09-01", "2024-03-29")
    returns = pd.DataFrame(rng.normal(0, .01, (len(days), 5)), index=days,
                           columns=["large", "mid", "bank", "dividend", "lowvol"])
    x = spreads(returns)
    returns["fund"] = x["market"] + x["size"] + .3 * x["bank"] + rng.normal(0, .001, len(days))
    initial = model_results(returns, 252)["joint"]
    assert json.loads(json.dumps(initial, allow_nan=False)) == initial
    returns.loc["2024-01-01":, "fund"] += .7 * x.loc["2024-01-01":, "bank"]
    changed = model_results(returns, 252)["joint"]
    assert changed["train"] == initial["train"]
    assert changed["oos_r2"] < initial["oos_r2"]
    assert initial["train"]["betas"]["bank"] == pytest.approx(.3, abs=.05)


def test_quarter_contributions_reconcile_to_same_interval_excess():
    day = "2026-07-01"
    returns = pd.DataFrame({"fund": .035, "large": .01, "mid": .02, "bank": .03,
                            "dividend": .02, "lowvol": .06}, index=pd.to_datetime([day]))
    result = quarterly_excess(returns, {"market": 1, "size": 1, "bank": .25,
                                         "dividend": .1, "lowvol": .1}, .001, day, day)
    components = ["broad", "bank", "dividend", "lowvol", "intercept", "residual"]
    assert result["bank"] == pytest.approx(.005)
    assert sum(result[key] for key in components) == pytest.approx(.015)
    assert result["arithmetic_excess"] == pytest.approx(.015)
