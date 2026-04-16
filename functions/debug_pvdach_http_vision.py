#!/usr/bin/env python3
"""Minimaler PV-D-A-CH HTTP-Vision-Repro-Call.

Nutzen:
  ./venv/bin/python debug_pvdach_http_vision.py /tmp/TEST.jpg --model gemini/gemini-flash-latest

Verhalten:
- liest API-Base + Bearer aus .PV_D-A-CHenv
- baut exakt die gleiche Bildsyntax wie PV D-A-CH:
  image_url.url = data:image/jpeg;base64,...
- schickt den Request an /v1/chat/completions
"""

import argparse
import json
import sys
import urllib.error
import urllib.request

from PIL import Image

import shared
from imagery import _image_to_b64


def build_payload(image_path, model, prompt, system_prompt):
    image = Image.open(image_path).convert("RGB")
    img_b64 = _image_to_b64(image)

    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({
        "role": "user",
        "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
        ],
    })

    return {
        "model": model,
        "messages": messages,
        "stream": False,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("image")
    parser.add_argument("--model", required=True)
    parser.add_argument("--prompt", default="Was siehst du darauf?")
    parser.add_argument("--system", default="")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--dump", help="Optionaler Pfad fuer den JSON-Body")
    args = parser.parse_args()

    env = shared.get_merged_env()
    api_base = shared.get_openai_compatible_api_base(env)
    api_key = (env.get("OPENAI_API_KEY", "") or env.get("OPENAI_KEY", "")).strip()

    if not api_base:
        raise SystemExit("OPENAI_API_BASE/OPENAI_BASE_URL/OPENAI_URL fehlt.")
    if not api_key:
        raise SystemExit("OPENAI_API_KEY fehlt.")

    payload = build_payload(args.image, args.model, args.prompt, args.system)
    payload_json = json.dumps(payload, ensure_ascii=False)

    if args.dump:
        with open(args.dump, "w", encoding="utf-8") as f:
            f.write(payload_json)

    print(f"url={api_base}/chat/completions")
    print(f"model={args.model}")
    print(f"payload_bytes={len(payload_json.encode('utf-8'))}")
    print(f"message_count={len(payload['messages'])}")

    request = urllib.request.Request(
        url=f"{api_base}/chat/completions",
        data=payload_json.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code}", file=sys.stderr)
        print(exc.read().decode("utf-8", errors="replace"), file=sys.stderr)
        raise SystemExit(1)
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)

    parsed = json.loads(body)
    print(json.dumps(parsed, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
