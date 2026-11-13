"""``python -m staylens``. Native code refused by Windows Smart App Control gets an explanation
instead of a traceback."""

import sys

from staylens.smart_app_control import explain, find_refusal

try:
    from staylens.cli import app

    app()
except (ImportError, OSError) as exc:
    refusal = find_refusal(exc)
    if refusal is None:
        raise
    sys.exit(explain([refusal]))
