"""Vision: Prompt-Bau, LiteLLM-Analyse, Roof Slope Correction."""

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

import shared
from imagery import _image_to_b64


def _normalize_openai_model(model):
    if model.startswith("openai/"):
        return model.split("/", 1)[1]
    return model


def _dump_openai_compatible_request(url, headers, payload):
    """Persist the exact outgoing HTTP request for debugging."""
    debug_dir = Path("/tmp/pv_dach_litellm_debug")
    debug_dir.mkdir(parents=True, exist_ok=True)

    payload_json = json.dumps(payload, ensure_ascii=False)
    (debug_dir / "last_request.json").write_text(payload_json, encoding="utf-8")
    (debug_dir / "last_request.meta").write_text(
        "\n".join([
            f"url={url}",
            *(f"header:{key}={value}" for key, value in headers.items()),
            f"payload_bytes={len(payload_json.encode('utf-8'))}",
        ]) + "\n",
        encoding="utf-8",
    )


def _call_openai_compatible(model, messages, timeout):
    env = shared.get_merged_env()
    api_base = shared.get_openai_compatible_api_base(env)
    if not api_base:
        raise RuntimeError("OpenAI-compatible API base is empty.")

    api_key = (env.get("OPENAI_API_KEY", "") or env.get("OPENAI_KEY", "")).strip()
    payload = {
        "model": _normalize_openai_model(model),
        "messages": messages,
        "stream": False,
    }

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    url = f"{api_base}/chat/completions"
    _dump_openai_compatible_request(url, headers, payload)

    request = urllib.request.Request(
        url=url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"OpenAI-compatible API error {exc.code} from {api_base}/chat/completions: {error_body[:400]}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Could not reach OpenAI-compatible API at {api_base}: {exc}"
        ) from exc

    parsed = json.loads(body)
    try:
        return parsed["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"Unexpected OpenAI-compatible response: {body[:400]}") from exc


def _call_litellm(model, messages, timeout, provider):
    import litellm

    call_kwargs = {
        "model": model,
        "messages": messages,
        "timeout": timeout,
    }

    if model.startswith("ollama/"):
        call_kwargs["api_base"] = "http://localhost:11434"
    elif model.startswith("kilocode/"):
        call_kwargs["model"] = f"openai/{model.split('/', 1)[1]}"
        call_kwargs["api_base"] = "https://api.kilo.ai/api/gateway/"
        call_kwargs["api_key"] = os.environ.get("KILOCODE_API_KEY", "")
    else:
        keys = shared.PROVIDER_KEYS.get(provider, [])
        if keys:
            idx = shared.KEY_INDEX.get(provider, 0)
            call_kwargs["api_key"] = keys[idx]

    litellm.cache = None  # Kein Response-Cache — base64-Payloads würden RAM fressen
    response = litellm.completion(**call_kwargs)
    result = response.choices[0].message.content.strip()
    del response
    return result


def build_prompt(config, calibration_info=None, crop_info=None,
                 main_image_num=1, extra_image_labels=None):
    """Baut System- und User-Prompt dynamisch aus [vision.questions] und [vision.prompts] Config.
    main_image_num: Nummer des Hauptbilds (für Referenz im Text).
    extra_image_labels: Liste von (label_str, nummer) für Extra-Bilder."""
    vision_cfg = config["vision"]
    questions = vision_cfg["questions"]
    prompts_cfg = vision_cfg.get("prompts", {})
    system_instruction = vision_cfg.get("system_instruction", "")
    include_certainty = vision_cfg.get("include_certainty", False)

    lines = []
    json_keys = []

    for key, spec in questions.items():
        lines.append(f"- {key} ({spec['type']}): {spec['question']}")
        json_keys.append(f'  "{key}": <{spec["type"]}>')
        if include_certainty:
            json_keys.append(f'  "{key}_certainty": <float 0.0-1.0>')

    if include_certainty:
        lines.append("")
        lines.append("Für JEDEN Key musst du zusätzlich einen <key>_certainty Wert (float 0.0-1.0) angeben, der deine Sicherheit bei der Einschätzung widerspiegelt.")

    imagery_cfg = config.get("imagery", {})
    edge = imagery_cfg.get("edge", 120)
    img_size = imagery_cfg.get("image_size", 768)
    do_overlay = imagery_cfg.get("overlay", True)
    do_double = imagery_cfg.get("double", True)

    user_prompt = f"Bild {main_image_num}: Analysiere das Satellitenbild und beantworte folgende Fragen:\n\n"

    # Bild-Beschreibung aus TOML-Prompts
    if do_overlay and do_double:
        user_prompt += prompts_cfg.get("double_image",
            "Das Bild besteht aus zwei Hälften. Links (①): Reines Satellitenbild. Rechts (②): dasselbe Gebiet mit dem Zielgebäude rot umrandet und beschriftet. Analysiere NUR das markierte Gebäude.") + "\n"
    elif do_overlay:
        user_prompt += prompts_cfg.get("single_overlay",
            "Das Zielgebäude ist rot umrandet und beschriftet. Analysiere NUR dieses Gebäude.") + "\n"
    else:
        user_prompt += prompts_cfg.get("single_clean",
            "Das Zielgebäude befindet sich in der Bildmitte.") + "\n"

    # Scale Hint
    scale_hint = prompts_cfg.get("scale_hint", "Bildausschnitt: {scale}x{scale} Meter bei {img_size}x{img_size} Pixeln.")
    user_prompt += scale_hint.format(scale=edge, img_size=img_size) + "\n"

    # Extra-Bilder Beschreibungen (Crop, Kalibrierung, etc.)
    if extra_image_labels:
        user_prompt += "\n"
        for label, num in extra_image_labels:
            user_prompt += f"Bild {num}: {label}\n"

    # Calibration Hint (textuelle Zusatzinfo)
    if calibration_info:
        cal_hint = prompts_cfg.get("calibration_hint",
            "Das Referenzbild zeigt ein {ref_label} ({ref_dimensions}, {ref_area_sqm} m², {ref_din}). Nutze es zur Maßstab-Einschätzung.")
        user_prompt += cal_hint.format(**calibration_info) + "\n"

    # Crop Hint
    if crop_info:
        crop_hint = prompts_cfg.get("crop_hint",
            "Der Crop zeigt {crop_w}x{crop_h} Meter, 1:1 Pixel ohne Skalierung.")
        user_prompt += crop_hint.format(**crop_info) + "\n"

    user_prompt += "\n"
    user_prompt += "\n".join(lines)
    user_prompt += "\n\nAntworte als JSON-Objekt mit genau diesen Keys:\n{\n"
    user_prompt += ",\n".join(json_keys)
    user_prompt += "\n}"

    return system_instruction.strip(), user_prompt


def analyze_image_vision(image, config, osm_context=None,
                         calibration_info=None, crop_info=None,
                         extra_image_labels=None):
    """Sendet EIN Grid-Bild an LiteLLM Vision-Modell. Gibt (result_dict, used_model) oder (None, None) zurück.
    Das Bild enthält alle Panels (clean, overlay, calibration, references, crop) als nummerierte Kacheln.
    extra_image_labels: Liste von (label_str, nummer) für die Panels ab ③."""
    vision_cfg = config["vision"]

    # Prompt bauen — Hauptbild-Panels ①+②, rest aus extra_image_labels
    system_prompt, user_prompt = build_prompt(config, calibration_info=calibration_info,
                                              crop_info=crop_info,
                                              main_image_num="1+2",
                                              extra_image_labels=extra_image_labels)

    if osm_context and config.get("osm", {}).get("include_in_vision", False):
        ctx_lines = [f"  {k}: {v}" for k, v in osm_context.items() if v]
        if ctx_lines:
            user_prompt += "\n\nBekannte OSM-Daten zu diesem Gebäude:\n" + "\n".join(ctx_lines)

    # EIN Bild — alles ist im Grid
    img_b64 = _image_to_b64(image)
    content_parts = [
        {"type": "text", "text": user_prompt},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
    ]

    models = [vision_cfg["model"]] + vision_cfg.get("fallback_models", [])
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({
        "role": "user",
        "content": content_parts,
    })

    if shared.VERBOSE:
        print(f"  [VERBOSE] Vision-Modellkette: {models}")
        print(f"  [VERBOSE] Prompt-Länge: {len(user_prompt)} Zeichen")
        print(f"  [VERBOSE] Bild-Größe: {len(img_b64)} bytes (base64)")

    # Großes base64-Bild freigeben — die Referenz lebt jetzt nur noch in messages
    del img_b64

    for model in models:
        # Provider aus Modellname ableiten (z.B. "anthropic/claude-haiku-4-5" → "anthropic")
        provider = model.split("/")[0] if "/" in model else ""

        for attempt in range(vision_cfg.get("max_retries", 3)):
            try:
                if shared.VERBOSE:
                    key_info = ""
                    keys = shared.PROVIDER_KEYS.get(provider, [])
                    if len(keys) > 1:
                        idx = shared.KEY_INDEX.get(provider, 0)
                        key_info = f" [key {idx+1}/{len(keys)}]"
                    print(f"  [VERBOSE] → {model}{key_info} (Versuch {attempt+1}/{vision_cfg.get('max_retries', 3)})")

                if shared.use_openai_compatible_api():
                    content = _call_openai_compatible(
                        model=model,
                        messages=messages,
                        timeout=vision_cfg["request_timeout"],
                    )
                else:
                    content = _call_litellm(
                        model=model,
                        messages=messages,
                        timeout=vision_cfg["request_timeout"],
                        provider=provider,
                    )
                content = content.strip()
                if content.startswith("```"):
                    content = content.split("\n", 1)[1] if "\n" in content else content[3:]
                    if content.endswith("```"):
                        content = content[:-3]
                    content = content.strip()
                result = json.loads(content)

                # Berechnetes Feld: potential_kwp
                module_count = result.get("potential_module_count")
                if module_count is not None:
                    result["potential_kwp"] = round(module_count * 430 / 1000, 2)

                del messages, content_parts
                return result, model
            except json.JSONDecodeError as e:
                print(f"  ⚠ {model} JSON-Parse-Fehler (Versuch {attempt+1}): {e}")
                continue
            except Exception as e:
                if (
                    not shared.use_openai_compatible_api()
                    and e.__class__.__name__ == "RateLimitError"
                ):
                    keys = shared.PROVIDER_KEYS.get(provider, [])
                    nxt = shared.KEY_INDEX.get(provider, 0) + 1
                    if nxt < len(keys):
                        shared.KEY_INDEX[provider] = nxt
                        print(f"  ⚠ Rate limit – rotiert zu {provider} Key {nxt+1}/{len(keys)}")
                        continue
                    print(f"  ⚠ {model} Rate limit, alle Keys aufgebraucht")
                    break  # nächstes Modell in der Fallback-Kette
                print(f"  ⚠ {model} fehlgeschlagen (Versuch {attempt+1}): {e}")
                continue
        print(f"  ✘ {model} aufgegeben")

    return None, None


def apply_roof_slope_correction(result, config):
    """Wendet Dachneigung-Multiplikator auf Flächenwerte an.
    Liest roof_type aus result, Multiplikator aus [vision.roof_slope_multiplier]."""
    multipliers = config.get("vision", {}).get("roof_slope_multiplier", {})
    if not multipliers:
        return result

    roof_type = result.get("roof_type", "")
    if not roof_type:
        return result

    mult = multipliers.get(roof_type, multipliers.get("default", 1.0))

    # Korrigierte Werte berechnen
    for key in ("roof_area_total_sqm", "roof_area_usable_sqm"):
        val = result.get(key)
        if val is not None:
            result[f"{key}_corrected"] = round(float(val) * mult, 2)

    result["roof_slope_multiplier_used"] = mult
    return result
