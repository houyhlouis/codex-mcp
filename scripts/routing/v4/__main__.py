"""Paired routing v4. Run from the repository root.

python -m scripts.routing.v4 --policy oracle --output DIR/positive
python -m scripts.routing.v4 --policy negative --output DIR/negative
python -m scripts.routing.v4 --replay DIR/positive

Controls use only synthetic fixtures. Pilot and formal command runs require
independent approval of the immutable --binding output. See protocol-v4.json.
Use a single absolute executable, without arguments or credentials. It receives
one incremental UTF-8 JSON line per decision. The first contains the client
protocol, settings, prompt and discovery. Later lines contain loaded descriptors,
a result or reconnected discovery. Every line includes the remaining monetary
and output limits. Return exactly one JSON action plus a usage object with
positive incremental input/output tokens, integer cost_microusd and digests
for the observed settings, fresh session and unique provider receipt. Exit
successfully at EOF. The trusted adapter enforces spending limits on its side.
"""

import argparse
import asyncio
from pathlib import Path

from ..protocol import compact
from ..study_actions import read_json
from ..study_protocol import digest
from .catalog import ARMS, DESIGN, require
from .design import MODES, PHASES
from .study import evaluate, replay, size


def main(args=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--output", type=Path)
    target.add_argument("--binding", action="store_true", help="Print registration binding without sampling")
    target.add_argument("--replay", type=Path)
    target.add_argument("--size", type=Path, help="Size before registration from a verified pilot and sizing JSON")
    p.add_argument("--policy", choices=("oracle", "negative", "command"), default="oracle")
    p.add_argument("--phase", choices=PHASES, default="control")
    p.add_argument("--loading", choices=MODES, default="both")
    p.add_argument("--presentation", choices=DESIGN["presentation"], default="primary")
    p.add_argument("--suite", choices=("historical", "development", "safety"))
    p.add_argument("--arms", choices=(*ARMS, *DESIGN["diagnostic_arms"]), nargs="+")
    p.add_argument("--cases", nargs="+")
    p.add_argument("--live-candidate", dest="live", action="store_true")
    p.add_argument("--retained-repair", action="store_true",
                   help="Preregister, size or replay the pinned repair replication with --live-candidate and --bundle-dir")
    for field in ("bundle-dir", "pilot-dir", "settings", "command", "registration", "holdout"):
        p.add_argument("--" + field, type=Path)
    p.add_argument("--registration-sha256")
    p.add_argument("--results-sha256", help="Independently archived command result digest for replay")
    p.add_argument("--pilot-registration-sha256")
    p.add_argument("--pilot-results-sha256")
    options = vars(p.parse_args(args))
    try:
        folder = options.pop("replay")
        sizing = options.pop("size")
        if sizing:
            require(not (options["command"] or options["settings"] or options["registration"]),
                    "Sizing takes no command, settings or formal registration")
            result = size(sizing, **{k: options[k] for k in ("bundle_dir", "live", "retained_repair", "pilot_dir",
                                                             "pilot_registration_sha256", "pilot_results_sha256")})
            print(compact(result).decode())
            return 0 if result["feasible"] else 2
        if folder is not None:
            require(not (options["settings"] or options["command"] or options["registration"]),
                    "Replay never launches an adapter. Provide only the registration digest")
            result = replay(folder, **{k: options[k] for k in
                                       ("bundle_dir", "live", "retained_repair", "holdout", "pilot_dir", "registration_sha256",
                                        "results_sha256", "pilot_registration_sha256", "pilot_results_sha256")})
        else:
            require(options.pop("results_sha256") is None, "Use --results-sha256 only with --replay")
            if options["settings"]:
                options["settings"] = read_json(options["settings"].read_bytes())
            result = asyncio.run(evaluate(**options))
            if options["binding"]:
                print(compact(result).decode())
                return 0
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError, OverflowError, OSError) as exc:
        p.error(str(exc) if type(exc) is ValueError else "Missing or invalid study records")
    print(f'v4 {result["policy"]} {result["loading"]} trials={result["trials"]}/{result["planned_trials"]} '
          f'decision={result["decision"]} safety_gate={result["safety_gate"]}')
    if result["policy"] != "command":
        print(f'Scripted checks passed {result["checks_passed"]}/{result["trials"]}. No model was evaluated.')
        return int(result["checks_passed"] != result["trials"])
    print("registration_sha256=" + options["registration_sha256"],
          "results_sha256=" + digest(compact(result) + b"\n"))
    return {"passed": 0, "failed": 1}.get(result["decision"], 2)


if __name__ == "__main__":
    raise SystemExit(main())
