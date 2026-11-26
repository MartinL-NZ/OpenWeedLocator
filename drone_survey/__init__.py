"""DJI mission -> Antonie image upload workflow.

Stages
------
1. ``wpml``      – build a DJI WPML waypoint mission (KMZ) from ordered points,
                   tagging every photo with the permanent Field ID.
2. ``fieldid``   – filename-safe Field ID suffixes and the reverse mapping.
3. ``store``     – SQLite record of fields, flights, images and dated uploads.
4. ``ingest``    – scan a DJI media folder, group photos into flights and link
                   each flight to its Field ID (or hold it for review).
5. ``antonie``   – Antonie API client interface (HTTP adapter + fake).
6. ``sync``      – idempotent, resumable upload of each flight to Antonie and
                   one-time model triggering once all images are attached.
7. ``cli``       – ``python -m drone_survey ...`` command line.
"""

__version__ = "0.1.0"
