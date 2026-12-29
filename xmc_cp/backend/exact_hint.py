"""Create a fresh incumbent using the unchanged production scheduler."""

from schedule_ranking import OVERALL_MPS
from scheduler import run


def generate_production_hint(data, options=None):
    """Use the caller's seed and decode budget with the overall MPS objective."""
    settings = dict(options or {}, optimizationObjective=OVERALL_MPS)
    return run(data, settings)
