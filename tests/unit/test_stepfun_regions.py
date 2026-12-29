"""Route StepFun instances without redirecting pre-existing credentials."""

import pytest

from api.db.provider_catalog import normalize_model_transport, provider_transport, provider_urls, regional_provider


def test_stepfun_regions() -> None:
    urls = {"default": "https://api.stepfun.ai/v1", "china": "https://api.stepfun.com/v1", "plan": "https://api.stepfun.com/step_plan/v1"}
    assert provider_urls("StepFun") == urls
    for region, url in {"": urls["china"], **urls}.items():
        assert regional_provider("StepFun", region) == "StepFun"
        draft = {"llm_factory": "StepFun", "api_key": "local", "region": region}
        assert normalize_model_transport(draft) == {**draft, "api_base": url}
        assert "api_base" not in draft
        for other, target in urls.items():
            if other == (region or "china"):
                assert provider_transport("StepFun", "local", target + "/", region) == ("local", target + "/", region)
            else:
                with pytest.raises(ValueError, match="conflicts with region"):
                    provider_transport("StepFun", "local", target, region)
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
    for url in (
        "https://api.stepfun.com/step_plan/v10",
        "http://api.stepfun.com/step_plan/v1",
        "https://api.stepfun.com:8443/step_plan/v1",
        "https://API.STEPFUN.COM/v1",
        "https://api.stepfun.com./v1",
        "https://api.stepfun.com/step_plan/v1?key=bad",
    ):
        with pytest.raises(ValueError, match="conflicts with region"):
            provider_transport("StepFun", "local", url, "plan")
