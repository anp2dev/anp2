"""Replay the ANP2 kernel and axiom checks with a pinned, sandboxed Lean project."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .public_api import body
from .recipes import DATA

LEAN = "4.35.0"
LEAN_COMMIT = "eb6cafb7290e8bd5f2937522d8d804f58f02bafc"
MATHLIB = "56a005855ea17e0b0958f73ec801ae140b0a1679"
MAX_SOURCE = 64 * 1024
SECONDS = 600
PREAMBLE = "import Mathlib\n\nopen scoped BigOperators PowerSeries.WithPiTopology\n\n"
SCOPES = PREAMBLE.removeprefix("import Mathlib\n")
HOLE = "by\n  sorry\n"
HEADER = re.compile(r"theorem (anp2_[a-z0-9_]+) :\n(.+) := ", re.DOTALL)
BLOCKED = re.compile(
    r"(?<![\w'])\b(?:sorry|sorryAx|admit|axiom|set_option|implemented_by|extern|unsafe|"
    r"native_decide|native|run_tac|run_elab|by_elab|elab|macro|syntax)\b(?![\w'])"
)
SB = Path("/usr/bin/sandbox-exec")
AUDIT_OK = "ANP2 axiom audit passed"

class JudgeError(Exception):
    pass


@dataclass(frozen=True)
class Statement:
    header: str
    name: str
    proposition: str

    @classmethod
    def from_template(cls, template: str) -> Statement:
        if not template.startswith(PREAMBLE) or not template.endswith(HOLE):
            raise JudgeError("invalid local statement template")
        header = template[len(PREAMBLE):-len(HOLE)]
        match = HEADER.fullmatch(header)
        if not match:
            raise JudgeError("invalid local theorem header")
        return cls(header, *match.groups())

    @property
    def prefix(self):
        return PREAMBLE + self.header


@dataclass(frozen=True)
class Grade:
    code: str
    reason: str

    @property
    def passed(self):
        return self.code == "passed"


class LeanRunner:
    """Run pinned Lean in a private directory with deny-by-default macOS sandboxing."""

    def __init__(self, project):
        if sys.platform != "darwin" or not SB.is_file():
            raise JudgeError("the Lean judge requires macOS sandbox-exec")
        toolchain = (project / "lean-toolchain").read_text().strip()
        if toolchain != f"leanprover/lean4:v{LEAN}":
            raise JudgeError("Lean toolchain pin mismatch")
        self.toolchain = Path.home() / ".elan/toolchains" / f"leanprover--lean4---v{LEAN}"
        self.bin = self.toolchain / "bin"
        manifest = json.loads((project / "lake-manifest.json").read_text())
        packages = manifest["packages"]
        if [p["rev"] for p in packages if p["name"] == "mathlib"] != [MATHLIB]:
            raise JudgeError("Mathlib manifest pin mismatch")
        self.libraries = [
            project / ".lake/packages" / package["name"] / ".lake/build/lib/lean"
            for package in packages
        ]
        mathlib = self.libraries[next(i for i, p in enumerate(packages) if p["name"] == "mathlib")]
        if not (mathlib / "Mathlib.olean").is_file():
            raise JudgeError("Mathlib cache is missing; run lake exe cache get")
        version = subprocess.run(
            [self.bin / "lean", "--version"], capture_output=True, text=True, timeout=10,
            env={"PATH": "/usr/bin:/bin"},
        )
        if version.returncode != 0 or LEAN_COMMIT not in version.stdout:
            raise JudgeError("Lean executable pin mismatch")

    def sandbox(self, work, executable, writable):
        targets = ["/System/Library", "/usr/lib", self.toolchain, work, *self.libraries]
        paths = " ".join(f"(subpath {json.dumps(str(path))})" for path in targets)
        executable_paths = [self.bin / executable]
        if executable == "leanchecker":
            executable_paths.append(self.bin / "lean")
        commands = " ".join(f"(literal {json.dumps(str(path))})" for path in executable_paths)
        write_work = f"(allow file-write* (subpath {json.dumps(str(work))}))" if writable else ""
        fork = "(allow process-fork)" if executable == "leanchecker" else ""
        return f"""(version 1)
(deny default)
(deny network*)
(allow file-read-metadata)
(allow file-read-data (literal "/" "/dev/urandom" "/dev/null"))
(allow file-read* file-map-executable {paths})
(allow file-write* (literal "/dev/null"))
{write_work}
(allow process-exec {commands})
{fork}
(allow sysctl-read)
"""

    def run(self, work, executable, args, deadline, *, writable=False):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(executable, SECONDS)
        env = {
            "PATH": str(self.bin) + ":/usr/bin:/bin",
            "HOME": str(work), "TMPDIR": str(work), "LANG": "en_US.UTF-8",
            "LEAN_PATH": os.pathsep.join(map(str, [work, *self.libraries])),
        }
        with tempfile.TemporaryFile(dir=work) as log:
            with subprocess.Popen(
                ["/bin/sh", "-c", 'ulimit -f 16384 && ulimit -c 0 && exec "$@"', "anp2",
                 SB, "-p", self.sandbox(work, executable, writable), self.bin / executable, *args],
                cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, start_new_session=True,
            ) as child:
                try:
                    code = child.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
                    raise
            log.seek(0)
            return code, log.read(256 * 1024).decode("utf-8", errors="replace")

    def lean(self, work, args, deadline, *, writable=False):
        flags = ["-M16384", "-j2", "-DmaxHeartbeats=0", "-DmaxRecDepth=4096"]
        return self.run(work, "lean", [*flags, *args], deadline, writable=writable)


TIMEOUT = Grade("timeout", "Lean exceeded the proof-checking time limit.")


def grade_source(stmt, source, *, seconds=SECONDS, runner=None):
    if not isinstance(source, str):
        return Grade("format", "Deliver one Lean source string in output.lean_source.")
    try:
        size = len(source.encode("utf-8"))
    except UnicodeError:
        return Grade("format", "Lean source must be valid UTF-8.")
    if size > MAX_SOURCE or "\x00" in source:
        return Grade("size", "Lean source exceeds 64 KiB or contains a NUL character.")
    source = source.replace("\r\n", "\n")
    if BLOCKED.search(source):
        return Grade("forbidden", "Lean source contains a restricted token.")
    if not source.startswith(stmt.prefix):
        return Grade("statement", "The import, scope line, and exact theorem header must match.")
    proof = source[len(stmt.prefix):]
    if not proof.strip():
        return Grade("format", "The theorem must have one complete Lean proof term.")
    if runner is None:
        project = os.environ.get("ANP2_LEAN_PROJECT")
        if not project:
            return Grade("unavailable", "Configure ANP2_LEAN_PROJECT for sandboxed Lean replay.")
        try:
            runner = LeanRunner(Path(project).expanduser().resolve())
        except (JudgeError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            return Grade("unavailable", "The pinned Lean, Mathlib or macOS sandbox is unavailable.")

    deadline = time.monotonic() + seconds
    with tempfile.TemporaryDirectory(prefix="anp2-proof-") as directory:
        work = Path(directory).resolve()
        support = (DATA / "ProofTerm.lean").read_text(encoding="utf-8")
        audit_support = (DATA / "Audit.lean").read_text(encoding="utf-8")
        (work / "Proof.term").write_text(proof, encoding="utf-8")
        (work / "Candidate.lean").write_text(
            f"{support}{SCOPES}{stmt.header}anp2_proof_term%\n",
            encoding="utf-8",
        )
        try:
            code, _ = runner.lean(
                work, ["-EhasSorry", "-o", "Candidate.olean", "Candidate.lean"],
                deadline, writable=True
            )
            if code or not (work / "Candidate.olean").is_file():
                return Grade("compile", "Lean did not compile the proof.")
            code, _ = runner.run(work, "leanchecker", ["Candidate"], deadline)
            if code:
                return Grade("kernel", "Lean could not replay the compiled declarations.")
            # Create the audit source after the proof process exits, and prohibit audit writes.
            (work / "Audit.lean").write_text(
                f"import Candidate\n{SCOPES}"
                f"def anp2Expected : Prop :=\n{stmt.proposition}\n\n"
                f"{audit_support}\n#print axioms {stmt.name}\n#anp2_audit {stmt.name}\n",
                encoding="utf-8",
            )
            code, log = runner.lean(work, ["--json", "Audit.lean"], deadline)
            if code or not any(
                line.startswith("{") and json.loads(line).get("data") == AUDIT_OK
                for line in log.splitlines()
            ):
                return Grade("audit", "The fixed theorem type or the axiom whitelist did not verify.")
        except subprocess.TimeoutExpired:
            return TIMEOUT
    return Grade("passed", "Lean compiled and replayed the exact theorem with only permitted axioms.")


def verify_lean(request, output):
    inputs = body(request).get("input")
    if not isinstance(inputs, dict):
        return None, "The request does not identify a supported Lean theorem."
    task = inputs.get("proof_task")
    if task not in ("erdos-473-finite", "partition-euler-product", "hurwitz-even-conjugation",
                    "erdos-290", "twin-primes"):
        return None, "The request does not identify a supported Lean theorem."
    template = (DATA / f"{task}.lean").read_text(encoding="utf-8")
    instructions = inputs.get("instructions")
    pin = f"Lean {LEAN} ({LEAN_COMMIT}) with Mathlib v{LEAN} ({MATHLIB})."
    if (not isinstance(instructions, str) or f"```lean\n{template.rstrip()}\n```" not in instructions
            or pin not in instructions):
        return None, "The signed theorem or toolchain differs from the bundled public task."
    stmt = Statement.from_template(template)
    source = output["lean_source"] if isinstance(output, dict) and output.keys() == {"lean_source"} else None
    try:
        grade = grade_source(stmt, source)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return None, "The sandboxed Lean replay could not complete."
    if grade.code in {"unavailable", "timeout"}:
        return None, grade.reason
    return grade.passed, grade.reason
