"""Route StepFun instances without redirecting pre-existing credentials."""

import pytest

from api.db.provider_catalog import provider_transport, provider_urls, regional_provider


def test_stepfun_regions() -> None:
    urls = {"default": "https://api.stepfun.ai/v1", "china": "https://api.stepfun.com/v1"}
    assert provider_urls("StepFun") == urls
    for region, url in {"": urls["china"], **urls}.items():
        assert regional_provider("StepFun", region) == "StepFun"
        for stored in (True, False):
            for base in ("", "https://private.invalid/corp/v1"):
                assert provider_transport("StepFun", "local", base, region, stored=stored) == ("local", base or url, region)
    assert provider_transport("StepFun", "local", urls["default"], "", stored=True)[1] == urls["default"]
    assert provider_transport("StepFun", "local", "https://private.invalid/v1", "office", stored=True)[1] == "https://private.invalid/v1"
    for region, base in (("unknown", "https://private.invalid/v1"), ("china", urls["default"]), ("default", urls["china"].upper() + "/")):
        with pytest.raises(ValueError):
            provider_transport("StepFun", "local", base, region)
    with pytest.raises(ValueError):
        regional_provider("StepFun", "unknown")
