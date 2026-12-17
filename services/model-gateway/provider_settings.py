"""Opt-in provider presets; legacy Scaleway settings retain their existing meaning."""

import json
import logging
import os
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from packages import privacy


@lru_cache(maxsize=1)
def presets() -> dict[str, Any]:
    text = Path(__file__).with_name("providers.yaml").read_text()
    value: dict[str, Any] = json.loads(
        "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
    )
    return value


def selected() -> dict[str, Any] | None:
    name = os.environ.get("ATLAS_PROVIDER")
    if not name:
        return None
    if name not in presets():
        raise ValueError("unknown_provider")
    return dict(presets()[name])


def validate_endpoint(value: str, local: bool = False) -> str:
    url = urlsplit(value)
    if (
        not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or (url.scheme != "https" and not (local and url.scheme == "http"))
    ):
        raise ValueError("provider_url_requires_https_without_credentials")
    return value.rstrip("/")


def owned(provider: str | None) -> bool:
    """Whether a preset is an owned or controlled endpoint (``"privacy": "owned"``)."""
    preset = presets().get(provider) if provider else None
    return isinstance(preset, dict) and preset.get("privacy") == "owned"


def require(provider: str | None, capability: str = "inference") -> None:
    """The privacy check of every provider call: credentials and endpoints of a shared
    provider are never handed out when the request's level does not allow it (Strict, or
    Enhanced while content cannot be pseudonymised)."""
    if not privacy.allows(capability) and not owned(provider):
        raise privacy.refusal(capability)


def endpoint() -> str:
    require(os.environ.get("ATLAS_PROVIDER"))
    preset = selected()
    value = (
        os.environ.get("ATLAS_PROVIDER_BASE_URL") or preset.get("base_url")
        if preset is not None
        else os.environ["SCW_GENERATIVE_BASE_URL"]
    )
    return validate_endpoint(
        str(value or ""), os.environ.get("ATLAS_PROVIDER") == "local"
    )


def api_key() -> str:
    require(os.environ.get("ATLAS_PROVIDER"))
    if selected() is None:
        return os.environ["SCW_GENERATIVE_API_KEY"]
    return os.environ.get("ATLAS_PROVIDER_API_KEY", "")


def api_key_for(provider: str) -> str:
    """Key of a routed provider, named by its preset (never hardcoded here)."""
    preset = presets().get(provider)
    if not preset or not preset.get("api_key_env"):
        raise ValueError("unknown_provider")
    require(provider)
    return os.environ.get(str(preset["api_key_env"]), "")


def key_configured(provider: str) -> bool:
    """Whether a routed provider has a key configured. A configuration check that hands
    no credential out: the routing policy is built at every privacy level, Strict
    included, and a strict request then calls owned targets only."""
    preset = presets().get(provider)
    if not preset or not preset.get("api_key_env"):
        raise ValueError("unknown_provider")
    return bool(os.environ.get(str(preset["api_key_env"])))


def owned_endpoint() -> str:
    value = os.environ.get("ATLAS_OWNED_VLLM_BASE_URL", "")
    if not value:
        raise privacy.refusal("inference")
    return validate_endpoint(
        value, urlsplit(value).hostname in {"localhost", "127.0.0.1", "::1"}
    )


def owned_api_key() -> str:
    return api_key_for("owned-vllm")


def preset_value(provider: str, key: str) -> Any:
    preset = presets().get(provider)
    if not preset:
        raise ValueError("unknown_provider")
    return preset.get(key)


def json_options(
    response_format: object, provider: str | None = None
) -> dict[str, Any]:
    # Internal state requests fall back to instructions on unverified providers.
    # Explicit developer-API response_format continues to pass through unchanged.
    name = os.environ.get("ATLAS_PROVIDER", "") if provider is None else provider
    if response_format and (
        not name or presets().get(name, {}).get("json_response_format") is True
    ):
        return {"response_format": response_format}
    return {}


REASONING_EFFORTS = ("none", "low", "medium", "high")


def reasoning_control(
    provider: str | None = None, model: str | None = None
) -> str | None:
    """How a provider turns reasoning on: the effort field, a template switch, or not at all."""
    name = os.environ.get("ATLAS_PROVIDER", "") if provider is None else provider
    if name in ("", "scaleway"):
        return "reasoning_effort"
    preset = presets().get(name, {})
    models = preset.get("reasoning_models")
    if models is not None and model not in models:
        return None
    control = preset.get("reasoning_control")
    return control if control in ("reasoning_effort", "enable_thinking") else None


def drop_empty_tools(body: dict[str, Any]) -> dict[str, Any]:
    """Remove tool fields that carry no tool, in place, for every provider.

    vLLM (the owned server) rejects `"tools": []` with HTTP 400 and a
    `tool_choice` without tools is meaningless; serverless APIs tolerate both.
    """
    if not body.get("tools"):
        for key in ("tools", "tool_choice", "parallel_tool_calls"):
            body.pop(key, None)
    return body


def request_options(
    body: dict[str, Any],
    provider: str | None = None,
    *,
    role: str | None = None,
    configured_effort: str = "none",
    reasoning_ceiling: str | None = None,
    reasoning_default: bool | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """The request as this provider and this model accept it."""
    adapted = _provider_options(
        body,
        provider,
        role=role,
        configured_effort=configured_effort,
        reasoning_ceiling=reasoning_ceiling,
        reasoning_default=reasoning_default,
        model=model,
    )
    return fixed_sampling(adapted, provider, model or adapted.get("model"))


def fixed_sampling(
    body: dict[str, Any], provider: str | None, model: object
) -> dict[str, Any]:
    """Leave out the sampling fields a model refuses, in place.

    Some reasoning models choose their own sampling and answer HTTP 400 to any
    temperature (preset field ``fixed_sampling_models``).
    """
    name = os.environ.get("ATLAS_PROVIDER", "") if provider is None else provider
    if model in (presets().get(name, {}).get("fixed_sampling_models") or ()):
        for key in ("temperature", "top_p", "top_k"):
            body.pop(key, None)
    return body


def _provider_options(
    body: dict[str, Any],
    provider: str | None = None,
    *,
    role: str | None = None,
    configured_effort: str = "none",
    reasoning_ceiling: str | None = None,
    reasoning_default: bool | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Provider-specific request body.

    `configured_effort` is the operator-configured reasoning effort chosen by the
    quality controller; a `reasoning_effort` found in the body (for example sent by
    an API client) never enables reasoning on its own.
    """
    name = os.environ.get("ATLAS_PROVIDER", "") if provider is None else provider
    body = dict(body)
    effort = configured_effort if configured_effort in REASONING_EFFORTS else "none"
    if name == "hetzner" and isinstance(messages := body.get("messages"), list):
        # Hetzner's chat template accepts system instructions only at the start.
        # Quality finalization/recovery adds instructions after tool evidence.
        # Merge only system messages; never promote untrusted history or mutate it.
        systems = [message for message in messages if message.get("role") == "system"]
        if systems:
            contents = [message["content"] for message in systems]
            body["messages"] = [
                {
                    "role": "system",
                    "content": "\n\n".join(contents)
                    if all(isinstance(content, str) for content in contents)
                    else [
                        part
                        for content in contents
                        for part in (
                            content
                            if isinstance(content, list)
                            else [{"type": "text", "text": content}]
                        )
                    ],
                },
                *[message for message in messages if message.get("role") != "system"],
            ]
    drop_empty_tools(body)
    if name not in ("", "scaleway"):
        body.pop("reasoning_effort", None)
    if name:
        body.update(presets()[name].get("request_options", {}))
    if name == "hetzner" and role == "code":
        thinking = (
            os.environ.get("ATLAS_CODE_THINKING")
            or str(presets()[name]["code_thinking"]).lower()
        )
        if thinking not in ("true", "false"):
            raise ValueError("invalid_code_thinking")
        body["chat_template_kwargs"] = {
            **body.get("chat_template_kwargs", {}),
            "enable_thinking": thinking == "true",
        }
        if thinking == "true":
            # The preset's effort=none would contradict the template switch.
            body.pop("reasoning_effort", None)
    if effort != "none":
        # A configured per-model effort (serverless.ServerlessPolicy.efforts).
        # The policy refuses it at load time for a provider without a control.
        control = reasoning_control(name, model)
        if control == "reasoning_effort":
            body["reasoning_effort"] = effort
        elif control == "enable_thinking":
            # The template switch has no level: any effort above none enables it.
            body["chat_template_kwargs"] = {
                **body.get("chat_template_kwargs", {}),
                "enable_thinking": True,
            }
            body.pop("reasoning_effort", None)
    elif reasoning_ceiling in REASONING_EFFORTS or (
        reasoning_ceiling is None and name not in ("", "scaleway") and model is not None
    ):
        if reasoning_default is False:
            return body
        if model is not None and reasoning_control(name, model) is None:
            # A model of the preset that does not reason (reasoning_models).
            return body
        preset = presets().get(name or "scaleway", {})
        values = preset.get("reasoning_values")
        if not isinstance(values, list):
            raise ValueError("reasoning_values_missing")
        accepted = tuple(
            value
            for value in values
            if isinstance(value, str) and value in REASONING_EFFORTS
        )
        if not accepted:
            return body
        if reasoning_ceiling is None:
            if "none" in accepted:
                return body
            # A model that cannot turn reasoning off (no "none" among its values)
            # reasons at the provider's default when no effort is sent: measured
            # 2026-11-14, an app call spent 9473 of 15460 tokens and 148 s
            # thinking before its first visible character. "none" asks for the
            # least reasoning, so it gets the lowest accepted effort.
            reasoning_ceiling = "none"
        ceiling = REASONING_EFFORTS.index(reasoning_ceiling)
        allowed = [
            value for value in accepted if REASONING_EFFORTS.index(value) <= ceiling
        ]
        body["reasoning_effort"] = min(allowed or accepted, key=REASONING_EFFORTS.index)
    return body


@lru_cache(maxsize=32)
def warn_unpriced(provider: str, model: str) -> None:
    logging.getLogger(__name__).warning(
        "Provider %s model %s: verified EUR price unavailable; monetary budget "
        "ceiling disabled, reported cost is unpriced (not free). Provider billing "
        "still applies. Token, tool and time limits remain enabled.",
        provider,
        model,
    )


# Roles that read images. Under a provider preset they all run on its vision
# model; "locate" (where named parts are drawn) falls back to "vision".
VISION_ROLES = ("vision", "visionprevious", "locate")


def configure(
    config: dict[str, Any], prices: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    preset = selected()
    if preset is None:
        return config, prices
    text = os.environ.get("ATLAS_TEXT_MODEL") or preset.get("text_model")
    fallback_text = os.environ.get(
        "ATLAS_TEXT_FALLBACK_MODEL", preset.get("text_fallback_model", "")
    )
    vision = os.environ.get("ATLAS_VISION_MODEL") or preset.get("vision_model")
    if not text:
        raise ValueError("provider_text_model_required")
    # A default Scaleway preset keeps distinct code, fast and vision fallback roles.
    if os.environ["ATLAS_PROVIDER"] == "scaleway" and not os.environ.get(
        "ATLAS_TEXT_MODEL"
    ):
        return code_model_override(config, prices, preset)
    roles: dict[str, Any] = {}
    rates: dict[str, Any] = {}
    for role in config:
        model = vision if role in VISION_ROLES and vision else text
        context = preset["context"]
        if isinstance(context, dict):
            context = context["vision" if role in VISION_ROLES and vision else "text"]
        price = (
            preset.get("vision_price", preset.get("price"))
            if model == vision
            else preset.get("price")
        )
        if model not in (preset.get("text_model"), preset.get("vision_model")):
            price = None
        factor = Decimal(1)
        if price and price["currency"] != "EUR":
            conversion = os.environ.get("ATLAS_USD_TO_EUR")
            if conversion:
                factor = Decimal(conversion)
                if not factor.is_finite() or factor <= 0:
                    raise ValueError("invalid_currency_conversion")
            else:
                price = None
        if price is None:
            warn_unpriced(os.environ["ATLAS_PROVIDER"], model)
        rates[model] = {
            "input_eur_per_mtok": str(Decimal(str(price["input"])) * factor)
            if price
            else "0",
            "output_eur_per_mtok": str(Decimal(str(price["output"])) * factor)
            if price
            else "0",
            "unpriced": price is None,
        }
        roles[role] = {
            "env": "ATLAS_VISION_MODEL" if role in VISION_ROLES else "ATLAS_TEXT_MODEL",
            "model": model,
            "fallback": "vision"
            if role in ("visionprevious", "locate")
            else "visionprevious"
            if role == "vision"
            else "text",
            "capabilities": {
                model: {
                    "context": int((os.environ.get("ATLAS_MODEL_CONTEXT") or context)),
                    "tools": True,
                    "vision": bool(vision and model == vision),
                }
            },
        }
    if fallback_text and fallback_text != text:
        fallback_price = preset.get("fallback_price")
        fallback_factor = Decimal(1)
        if fallback_price and fallback_price["currency"] != "EUR":
            conversion = os.environ.get("ATLAS_USD_TO_EUR")
            if conversion:
                fallback_factor = Decimal(conversion)
                if not fallback_factor.is_finite() or fallback_factor <= 0:
                    raise ValueError("invalid_currency_conversion")
            else:
                fallback_price = None
        if fallback_price is None:
            warn_unpriced(os.environ["ATLAS_PROVIDER"], fallback_text)
        rates[fallback_text] = {
            "input_eur_per_mtok": str(
                Decimal(str(fallback_price["input"])) * fallback_factor
            )
            if fallback_price
            else "0",
            "output_eur_per_mtok": str(
                Decimal(str(fallback_price["output"])) * fallback_factor
            )
            if fallback_price
            else "0",
            "unpriced": fallback_price is None,
        }
        roles["text_fallback"] = {
            "env": "ATLAS_TEXT_FALLBACK_MODEL",
            "model": fallback_text,
            "fallback": "text",
            "capabilities": {
                fallback_text: {
                    "context": int(
                        os.environ.get("ATLAS_MODEL_CONTEXT")
                        or (
                            preset["context"]["text"]
                            if isinstance(preset["context"], dict)
                            else preset["context"]
                        )
                    ),
                    "tools": True,
                    "vision": False,
                }
            },
        }
        for role in ("text", "code", "fast"):
            if role in roles:
                roles[role]["fallback"] = "text_fallback"
    return code_model_override(roles, rates, preset)


def code_model_override(
    roles: dict[str, Any], rates: dict[str, Any], preset: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    # An empty operator setting deliberately restores the preset default.
    model = os.environ.get("ATLAS_CODE_MODEL") or preset.get("code_model")
    if not model:
        return roles, rates
    roles, rates = dict(roles), dict(rates)
    entry = roles["code"]
    metadata = preset.get("code_models", {}).get(model, {})
    capabilities = dict(entry["capabilities"][entry["model"]])
    if model != entry["model"]:
        capabilities["vision"] = False
    if metadata:
        capabilities["context"] = int(
            os.environ.get("ATLAS_MODEL_CONTEXT") or metadata["context"]
        )
    if model not in rates:
        price = metadata.get("price")
        if price is not None and price.get("currency") != "EUR":
            raise ValueError("code_model_price_requires_eur")
        if price is None:
            warn_unpriced(os.environ["ATLAS_PROVIDER"], model)
        rates[model] = dict(
            input_eur_per_mtok=str(price["input"]) if price else "0",
            output_eur_per_mtok=str(price["output"]) if price else "0",
            unpriced=price is None,
        )
    roles["code"] = dict(
        entry, env="ATLAS_CODE_MODEL", model=model, capabilities={model: capabilities}
    )
    return roles, rates
