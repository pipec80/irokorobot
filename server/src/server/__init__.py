"""OMNiBot 2000 — homelab AI processing server."""

import os

# Before any library reads it: even a local-only load of the speaker model makes `huggingface_hub`
# ask huggingface.co for its agent registry once a day. Model downloads do not depend on this.
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
