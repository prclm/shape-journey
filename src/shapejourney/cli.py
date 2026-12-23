from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

from .brief import build_brief, load_brief, validate_brief
from .pipeline import generate
from .providers import FileProvider, ImageProvider, LiteLLMChatProvider, LiteLLMProvider
from .refinement import refine_step


_ACCEPTABLE_ISSUE_PREFIXES = (
    "Expected one connected component; found ",
    "Internal cutouts are not allowed by the brief; found ",
)


def positive_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="plotter-svg")
    commands = parser.add_subparsers(dest="command", required=True)

    refine_parser = commands.add_parser("refine", help="Interactively refine and approve a design brief")
    refine_parser.add_argument("--prompt", required=True, help="Initial design idea")
    refine_parser.add_argument("--width", type=positive_float, default=120, help="Canvas width in mm")
    refine_parser.add_argument("--height", type=positive_float, default=100, help="Canvas height in mm")
    refine_parser.add_argument("--output", type=Path, required=True, help="Approved JSON brief")

    generate_parser = commands.add_parser("generate", help="Generate a one-color SVG")
    source = generate_parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt", help="Already approved design description")
    source.add_argument("--brief", type=Path, help="Approved JSON brief from refine")
    generate_parser.add_argument("--width", type=positive_float, help="Canvas width in mm (default: 120)")
    generate_parser.add_argument("--height", type=positive_float, help="Canvas height in mm (default: 100)")
    generate_parser.add_argument("--output", type=Path, required=True, help="Output SVG file")
    generate_parser.add_argument("--input", type=Path, help="Use a local raster instead of LiteLLM")
    generate_parser.add_argument("--no-cutouts", action="store_true",
                                 help="Disallow cutouts when generating from --prompt")
    generate_parser.add_argument("--candidates", type=int, default=None)
    generate_parser.add_argument("--threshold", type=int, default=128)
    generate_parser.add_argument("--min-detail-mm", type=positive_float, default=1.0)
    generate_parser.add_argument("--min-cutout-mm", type=positive_float, default=1.0)
    generate_parser.add_argument(
        "--close-small-cutouts", action="store_true",
        help="Close internal cutouts below --min-cutout-mm; leave other findings unchanged",
    )
    generate_parser.add_argument(
        "--review-findings", action="store_true",
        help="Interactively review and optionally accept non-integrity findings",
    )

    serve_parser = commands.add_parser("serve", help="Run the private Shape Journey HTTP API")
    serve_parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    serve_parser.add_argument("--port", type=int, default=8000, help="HTTP port")
    return parser


def _require_env(parser: argparse.ArgumentParser, model_key: str) -> tuple[str, str, str]:
    keys = ("LITELLM_BASE_URL", "LITELLM_API_KEY", model_key)
    missing = [key for key in keys if not os.environ.get(key, "").strip()]
    if missing:
        parser.error("Missing environment variables: " + ", ".join(missing))
    return os.environ[keys[0]], os.environ[keys[1]], os.environ[keys[2]]


def _refine(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if not args.prompt.strip():
        parser.error("--prompt must not be empty")
    if args.output.suffix.lower() != ".json":
        parser.error("--output must be a JSON filename")
    base_url, api_key, model = _require_env(parser, "LITELLM_REFINEMENT_MODEL")
    provider = LiteLLMChatProvider(base_url, api_key, model)
    history: list[dict[str, object]] = []
    force_final = False
    while True:
        step = refine_step(provider, args.prompt, args.width, args.height, history, force_final)
        if step.ready:
            break
        print(f"\n{step.question}")
        for label, choice in zip(("A", "B", "C"), step.choices):
            print(f"{label}. {choice}")
        print("D. My own description")
        print("Type 'done' to finish questions, or answer in your own words.")
        while True:
            answer = input("> ").strip()
            if answer:
                break
            print("Please enter an answer.")
        if answer.casefold() in {"done", "finish", "fertig"}:
            force_final = True
            continue
        if answer.upper() == "D":
            while True:
                answer = input("Your description: ").strip()
                if answer:
                    break
                print("Please enter an answer.")
        elif answer.upper() in {"A", "B", "C"}:
            label = answer.upper()
            answer = f"{label}. {step.choices[ord(label) - ord('A')]}"
        history.append({"question": step.question, "choices": step.choices, "answer": answer})
        force_final = len(history) >= 3

    step.brief.refinement = {
        "completed": True,
        "user_approved": False,
        "original_idea": args.prompt,
        "model": model,
        "history": history,
    }
    print("\nProposed design brief:")
    print(json.dumps(step.brief.to_dict(), indent=2, ensure_ascii=False))
    while True:
        answer = input("Approve this brief? [y/n] ").strip().casefold()
        if answer in {"n", "no", "nein"}:
            print("Brief not approved; no file was written.")
            return 1
        if answer in {"y", "yes", "j", "ja"}:
            break
        print("Please answer y or n.")
    step.brief.refinement["user_approved"] = True
    validate_brief(step.brief)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(step.brief.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Approved brief saved to {args.output}")
    return 0


def _generate(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.output.suffix.lower() != ".svg":
        parser.error("--output must be an SVG filename")
    if args.review_findings and not sys.stdin.isatty():
        parser.error("--review-findings requires an interactive terminal")
    if not 0 <= args.threshold <= 255:
        parser.error("--threshold must be between 0 and 255")
    if args.brief:
        if args.width is not None or args.height is not None or args.no_cutouts:
            parser.error("--width, --height and --no-cutouts cannot override an approved brief")
        brief = load_brief(args.brief)
    else:
        if not args.prompt.strip():
            parser.error("--prompt must not be empty")
        brief = build_brief(args.prompt, args.width or 120, args.height or 100)
        brief.constraints.internal_cutouts = not args.no_cutouts
    count = args.candidates if args.candidates is not None else (1 if args.input else 3)
    if count < 1:
        parser.error("--candidates must be at least 1")
    model = None
    provider: ImageProvider
    if args.input:
        if count != 1:
            parser.error("--input supports exactly one candidate")
        provider = FileProvider(args.input)
        provider_name = "file"
    else:
        base_url, api_key, model = _require_env(parser, "LITELLM_IMAGE_MODEL")
        provider = LiteLLMProvider(base_url, api_key, model)
        provider_name = "litellm"
    report = generate(
        brief, provider, args.output, count, args.threshold, args.min_detail_mm,
        args.min_cutout_mm, provider_name, model, args.close_small_cutouts,
    )
    if args.review_findings:
        print(f"Preview: {args.output.with_suffix('.preview.png')}")
        print(f"Diagnostic preview: {args.output.with_suffix('.diagnostic.png')}")
        print(json.dumps({"status": report["status"], "issues": report["issues"],
                          "warnings": report["warnings"]}, indent=2))
        blocking_issues = [
            issue for issue in report["issues"]
            if not issue.startswith(_ACCEPTABLE_ISSUE_PREFIXES)
        ]
        if blocking_issues:
            report["user_decision"] = {
                "decision": "blocked",
                "accepted_issues": [],
                "accepted_warnings": [],
            }
            print("These artifact-integrity findings cannot be accepted:")
            for issue in blocking_issues:
                print(f"- {issue}")
            result = 1
        else:
            while True:
                try:
                    answer = input("Keep this design with these findings? [y/n] ").strip().casefold()
                except (EOFError, KeyboardInterrupt):
                    print("\nReview cancelled; findings were not accepted.", file=sys.stderr)
                    report["user_decision"] = {
                        "decision": "cancelled",
                        "accepted_issues": [],
                        "accepted_warnings": [],
                    }
                    result = 1
                    break
                if answer in {"y", "yes", "j", "ja"}:
                    report["user_decision"] = {
                        "decision": "accepted_with_findings",
                        "accepted_issues": report["issues"],
                        "accepted_warnings": report["warnings"],
                    }
                    result = 0
                    break
                if answer in {"n", "no", "nein"}:
                    report["user_decision"] = {
                        "decision": "declined",
                        "accepted_issues": [],
                        "accepted_warnings": [],
                    }
                    result = 1
                    break
                print("Please answer y or n.")
        report_path = args.output.with_suffix(".report.json")
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    else:
        result = 0 if report["passed"] else 1
    print(json.dumps({"output": str(args.output), "status": report["status"],
                      "issues": report["issues"], "warnings": report["warnings"],
                      "preview": str(args.output.with_suffix(".preview.png")),
                      "diagnostic_preview": str(args.output.with_suffix(".diagnostic.png")),
                      "user_decision": report.get("user_decision")}, indent=2))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "refine":
            return _refine(args, parser)
        if args.command == "generate":
            return _generate(args, parser)
        if not 1 <= args.port <= 65535:
            parser.error("--port must be between 1 and 65535")
        import uvicorn

        uvicorn.run("shapejourney.api:create_app", factory=True, host=args.host, port=args.port)
        return 0
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled; no brief was approved.", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
