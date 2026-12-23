from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

from .brief import build_brief
from .pipeline import generate
from .providers import FileProvider, LiteLLMProvider


def positive_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="plotter-svg")
    commands = parser.add_subparsers(dest="command", required=True)
    generate_parser = commands.add_parser("generate", help="Generate a one-color SVG")
    generate_parser.add_argument("--prompt", required=True, help="Approved design description")
    generate_parser.add_argument("--width", type=positive_float, default=120, help="Canvas width in mm")
    generate_parser.add_argument("--height", type=positive_float, default=100, help="Canvas height in mm")
    generate_parser.add_argument("--output", type=Path, required=True, help="Output SVG file")
    generate_parser.add_argument("--input", type=Path, help="Use a local raster instead of LiteLLM")
    generate_parser.add_argument("--candidates", type=int, default=None)
    generate_parser.add_argument("--threshold", type=int, default=128)
    generate_parser.add_argument("--min-detail-mm", type=positive_float, default=1.0)
    generate_parser.add_argument("--min-cutout-mm", type=positive_float, default=1.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.prompt.strip():
        parser.error("--prompt must not be empty")
    if args.output.suffix.lower() != ".svg":
        parser.error("--output must be an SVG filename")
    if not 0 <= args.threshold <= 255:
        parser.error("--threshold must be between 0 and 255")
    count = args.candidates if args.candidates is not None else (1 if args.input else 3)
    if count < 1:
        parser.error("--candidates must be at least 1")
    try:
        model = None
        if args.input:
            if count != 1:
                parser.error("--input supports exactly one candidate")
            provider = FileProvider(args.input)
            provider_name = "file"
        else:
            missing = [key for key in ("LITELLM_BASE_URL", "LITELLM_API_KEY", "LITELLM_IMAGE_MODEL")
                       if not os.environ.get(key, "").strip()]
            if missing:
                parser.error("Missing environment variables: " + ", ".join(missing))
            model = os.environ["LITELLM_IMAGE_MODEL"]
            provider = LiteLLMProvider(os.environ["LITELLM_BASE_URL"], os.environ["LITELLM_API_KEY"], model)
            provider_name = "litellm"
        report = generate(
            build_brief(args.prompt, args.width, args.height), provider, args.output, count,
            args.threshold, args.min_detail_mm, args.min_cutout_mm, provider_name, model,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"output": str(args.output), "status": report["status"],
                      "issues": report["issues"], "warnings": report["warnings"]}, indent=2))
    return 0 if report["passed"] else 1
