"""preprocessing 请求白名单测试。"""

from backend.shared.training.preprocessing_request import normalize_preprocessing_cfg


def test_keeps_supported_fields() -> None:
    out = normalize_preprocessing_cfg({
        "enabled": True,
        "winsor": True,
        "winsor_quantiles": [0.025, 0.975],
        "standardize": "rank",
        "fill": "zero",
    })
    assert out == {
        "enabled": True,
        "winsor": True,
        "winsor_quantiles": [0.025, 0.975],
        "standardize": "rank",
        "fill": "zero",
    }


def test_drops_invalid_and_keeps_defaults() -> None:
    out = normalize_preprocessing_cfg({
        "enabled": True,
        "winsor_quantiles": [0.5, 0.4],
        "standardize": "bogus",
        "fill": "bogus",
    })
    assert out == {"enabled": True, "winsor": True}


def test_non_dict_returns_none() -> None:
    assert normalize_preprocessing_cfg(None) is None
    assert normalize_preprocessing_cfg("rank") is None


def test_missing_sentinels_survive_normalization():
    out = normalize_preprocessing_cfg({
        "enabled": True, "winsor": True, "missing_sentinels": [0, "-1", "bad", 0],
    })
    assert out["missing_sentinels"] == [0.0, -1.0]
