"""Othman (عثمان): a calibrated personal assistant (package: calibrated-assistant).

The assistant answers true/false statements with a confidence, then asks a public
calibration service (the Mizan practice test, over MCP) how well calibrated it was.
It is a personal learning project and uses the service exactly like any outside user.
"""

__version__ = "0.2.0"
# Mizan agent_id, bound to the existing public-path key. Do not change without a
# new key and owner approval: agent_id is first-come and is the identity on the ledger.
AGENT_NAME = "calibrated-assistant"
# Public / product display name. Used in the UI, prompts, and the optional
# mizan_try agent_name field (practice only; not shown publicly by Mizan).
DISPLAY_NAME = "Othman"
DISPLAY_NAME_AR = "عثمان"
