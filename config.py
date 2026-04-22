# Salesforce credentials for JWT Bearer flow.
# If SF_ACCESS_TOKEN is set, authentication is skipped entirely.

SF_ACCESS_TOKEN = ""
SF_INSTANCE_URL = ""  # e.g. "https://testtest-dev-ed.develop.my.salesforce.com"

# JWT Bearer flow settings
SF_CLIENT_ID = ""  # Connected App consumer key
SF_USERNAME = ""  # Salesforce username
SF_PRIVATE_KEY_FILE = "private.pem"  # Path to your RSA private key
SF_LOGIN_URL = "https://login.salesforce.com"  # Use "https://test.salesforce.com" for sandbox
