"""Integration constants."""

import logging

DOMAIN = "roborock_intelligent_cleaning"
CONF_VACUUM = "vacuum_entity_id"
CONF_REGISTRY_ID = "vacuum_registry_id"
LOGGER = logging.getLogger(__package__)
SIGNAL_HISTORICAL_ROUTE = f"{DOMAIN}_historical_route_{{}}"
