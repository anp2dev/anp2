import os
from pathlib import Path

# The in-process relay starts in module-scoped fixtures and reads its
# reserved-name policy from this variable. Use the synthetic fixture kept
# with the relay tests unless a policy file is already configured.
os.environ.setdefault(
    "ANP2_RESERVED_LABELS",
    str(Path(__file__).resolve().parents[2] / "relay/tests/fixtures/reserved-labels.json"),
)
