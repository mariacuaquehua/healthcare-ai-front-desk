"""
The Google SDKs, imported in one place.

They come with the `gcp` extra (pyproject.toml). Without it each name is
None: the app still runs locally and in CI, where nothing uses them, and
`front_desk_agent.config.get_provider` refuses to start on GCP.
"""

try:
    from google import genai
    from google.api_core.client_options import ClientOptions
    from google.api_core.exceptions import NotFound
    from google.cloud import (
        bigquery,
        dlp_v2,
        firestore,
        modelarmor_v1,
        storage,
    )
    from google.cloud import discoveryengine_v1 as discoveryengine
except ImportError:
    genai = ClientOptions = NotFound = bigquery = dlp_v2 = discoveryengine = None
    firestore = modelarmor_v1 = storage = None

try:
    # Not in the `gcp` extra: a second barrier against its cost
    # (requirements.txt).
    from google.cloud import monitoring_v3
except ImportError:
    monitoring_v3 = None

__all__ = [
    "ClientOptions",
    "NotFound",
    "bigquery",
    "discoveryengine",
    "dlp_v2",
    "firestore",
    "genai",
    "modelarmor_v1",
    "monitoring_v3",
    "storage",
]
