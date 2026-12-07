"""Integration constants."""

import logging
from datetime import time

DOMAIN = "roborock_intelligent_cleaning"
CONF_VACUUM = "vacuum_entity_id"
CONF_REGISTRY_ID = "vacuum_registry_id"
CONF_V9_FLOOR = "v9_floor"
V9_EARLIEST_START_ID = "rr_earliest_start"
DEFAULT_MORNING_START = time(8)
LOGGER = logging.getLogger(__package__)
SIGNAL_HISTORICAL_ROUTE = f"{DOMAIN}_historical_route_{{}}"
SIGNAL_RUN_HISTORY = f"{DOMAIN}_run_history_{{}}"
SIGNAL_REMAINING_COVERAGE = f"{DOMAIN}_remaining_coverage_{{}}"
SIGNAL_PLANNED_AREA = f"{DOMAIN}_planned_area_{{}}"
