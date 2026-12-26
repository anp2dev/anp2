"""Compare verify_translation in two trusted local verifier files.

Cases map each French source to a list of English answers.
Exit 1 for new failures, 2 for incomplete comparisons, otherwise 0.
"""
import argparse
import json
import runpy
from pathlib import Path

CONTROLS = Path(__file__).with_name("positive_controls_fr_en.json")
EVENT_CHECKS = {"request and result event kinds", "delivery references"}


def load_cases(path):
    controls = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(controls, dict):
        raise ValueError("Expected a map of sources to answers.")
    cases = []
    for source, answers in controls.items():
        if not isinstance(answers, list) or not all(isinstance(a, str) for a in answers):
            raise ValueError(f"Expected a list of strings for {source!r}.")
        cases.extend((source, answer) for answer in answers)
    if not cases:
        raise ValueError("No cases to compare.")
    return cases


def load_version(label, path):
    module = runpy.run_path(str(path))
    catalog = module.get("CHECK_CATALOG")
    checked = module.get("VERIFIED_CHECKS")
    if catalog is None or checked is None:
        print(f"{label} exclusions: check list unavailable.")
    else:
        excluded = [item for item in catalog if item in EVENT_CHECKS or item not in checked]
        print(f"{label} exclusions: {', '.join(excluded) or 'none'}.")
    return module["verify_translation"], catalog


def evaluate(check, source, answer):
    verdict, reasons = check(source, answer)
    if (verdict not in ("passed", "failed") or not isinstance(reasons, list)
            or not all(isinstance(reason, str) for reason in reasons)):
        raise ValueError("Invalid verdict or reasons.")
    return verdict, reasons


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old", type=Path, metavar="OLD.py")
    parser.add_argument("new", type=Path, metavar="NEW.py")
    parser.add_argument("cases", type=Path, nargs="?", default=CONTROLS, metavar="CASES.json")
    args = parser.parse_args()
    print("Only verify_translation (fr to en). Excluded: verify_result, event checks, "
          "network calls, AI, and publishing.")
    try:
        cases = load_cases(args.cases)
        old, old_catalog = load_version("Old", args.old)
        new, new_catalog = load_version("New", args.new)
    except Exception as exc:
        print(f"Could not compare: {type(exc).__name__}: {exc}")
        return 2

    if old_catalog is not None and new_catalog is not None:
        for label, items, other in (("Old", old_catalog, new_catalog),
                                    ("New", new_catalog, old_catalog)):
            for item in items:
                if item not in other:
                    print(f"{label} catalog only: {item}")

    counts = {"passed -> failed": 0, "failed -> passed": 0, "reasons only": 0,
              "unchanged": 0, "could not compare": 0}
    for source, answer in cases:
        name = f"{source!r} / {answer!r}"
        side = "old"
        try:
            before = evaluate(old, source, answer)
            side = "new"
            after = evaluate(new, source, answer)
        except Exception as exc:
            counts["could not compare"] += 1
            print(f"Could not compare {name} ({side}): {type(exc).__name__}: {exc}")
            continue
        if before == after:
            counts["unchanged"] += 1
            continue
        change = "reasons only" if before[0] == after[0] else f"{before[0]} -> {after[0]}"
        counts[change] += 1
        print(f"{change}: {name}\n  Old: {before[1]}\n  New: {after[1]}")

    print(f"{len(cases)} cases. " + ", ".join(f"{key}: {n}" for key, n in counts.items()))
    if counts["passed -> failed"]:
        return 1
    return 2 if counts["could not compare"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
