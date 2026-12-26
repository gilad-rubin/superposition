"""The installed ``sp`` command: a thin operator veneer over the SDK.

Private by name and by contract — the supported surface is the executable
(``sp whoami``, ``sp get``, …) and the SDK it calls, never these modules.
One seam: ``connect`` → ``login`` → ``Session``. No service layer, no gate
routes of its own, no store access, no local state.
"""
