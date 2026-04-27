"""Entry point: python -m quopilot"""

from quopilot import config
from quopilot.server import app
from quopilot.storage.cache import ensure_product_indexes, ensure_validation_indexes
from quopilot.rules.validation import sync_validation_rules, sync_field_metadata
from quopilot.rules.product import sync_product_rules

ensure_product_indexes()
ensure_validation_indexes()

print("Syncing product rules from Salesforce...")
try:
    count = sync_product_rules()
    print(f"Synced {count} product rule(s).")
except Exception as e:
    print(f"Product rule sync failed (will retry on first request): {e}")

if config.SYNC_OBJECT_TYPES:
    print(f"Syncing validation rules for: {', '.join(config.SYNC_OBJECT_TYPES)}")
    for obj in config.SYNC_OBJECT_TYPES:
        try:
            rule_count = sync_validation_rules(obj)
            sync_field_metadata(obj)
            print(f"  {obj}: {rule_count} rule(s)")
        except Exception as e:
            print(f"  {obj}: sync failed (will retry on first request): {e}")
else:
    print("No SYNC_OBJECT_TYPES configured — validation rules will sync on first request.")

app.run(port=5001, debug=True)
