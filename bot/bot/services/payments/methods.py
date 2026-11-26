from __future__ import annotations

ONLINE_METHODS: tuple[tuple[str, str], ...] = (
    ("СБП", "sbp"),
    ("Криптовалюта", "crypto"),
    ("Cryptobot", "cryptobot"),
    ("xRocket", "xrocket"),
)

METHOD_LABELS = {code: label for label, code in ONLINE_METHODS}
