"""Certificate-only files for extra trust roots."""

import re

CERTIFICATES = re.compile(
    r"(?:\s*-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----)+\s*"
)
