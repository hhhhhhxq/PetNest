"""Use the Mac's CA bundle instead of paths on the Python build host."""

import os


# The python.org build may look under /Library/Frameworks/Python.framework,
# which does not need to be installed on a user's Mac. Honor explicit overrides.
if os.path.isfile("/etc/ssl/cert.pem"):
    os.environ.setdefault("SSL_CERT_FILE", "/etc/ssl/cert.pem")
