"""Use the packaged v3 workbook, independent of the operator's active uploads."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'xmc_cp'
WORKBOOK = next(PACKAGE.glob('*.xlsx'))
sys.path.insert(0, str(PACKAGE / 'backend'))

from server_core import PRODUCTION_DEFAULTS, load_config


def case_config():
    config = load_config(PRODUCTION_DEFAULTS)
    config['dataSource'].update(path=str(WORKBOOK), month='2026-09')
    config['scheduling'].update(strictMonthlyCompletion=True, waferResume=True,
                                temperatureSetupMinutes=240, physicalCardCapacity=True,
                                bakeBatchWaferLimit=50, borrowTwoWaferGrace=False)
    return config
