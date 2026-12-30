"""Hard-delete an S3 photo object (and all its versions) by URL.

Used by account anonymisation to erase personal-data photos per DPDP §12.

Design decision (2026-12-30, YB): hard delete, no placeholder. The UI
falls back to the default avatar wherever the photo used to appear.
Strictest reading of DPDP erasure — bytes are gone, no residue, no
identifiable marker that the user ever existed with a photo.

Alternatives considered + rejected:
- "Photo deleted per user request" placeholder image → reveals that a
  user existed and chose to be deleted; weaker erasure.
- Overwrite S3 object with generic placeholder bytes → bytes retained
  under a different name; not true erasure.

Error handling: log and continue. S3 infrastructure failure must never
block the user's right to anonymisation — the DB-level scrub proceeds
regardless. If a specific delete fails we log it; a future reconciliation
sweep can mop up orphaned S3 objects for already-anonymised users.

Bucket versioning: `rootstalk-prod-media` has versioning enabled (safe
default for accidental overwrites). This means a plain `DeleteObject`
only adds a delete marker — the original object persists as a prior
version. For true DPDP erasure we must explicitly delete all versions.
"""
from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import urlparse

from app.config import settings

logger = logging.getLogger(__name__)


def _s3_key_from_url(url: str) -> Optional[str]:
    """Parse the S3 object key from a RootsTalk media URL.

    Accepts current + legacy bucket URL formats (the legacy
    `tene-drs-prod-media` URL may still appear in old `photo_url`
    column values for users whose records weren't touched since the
    2026-12-26 S3 migration — same object, same key, migrated).

    Returns None if the URL doesn't look like an S3 object URL we own
    (e.g., external URL, placeholder dev URL, malformed).
    """
    if not url or not isinstance(url, str) or not url.startswith("http"):
        return None
    try:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        is_ours = (
            host.startswith("rootstalk-prod-media.s3.")
            or host.startswith("tene-drs-prod-media.s3.")
        )
        if not is_ours:
            return None
        key = parsed.path.lstrip("/")
        return key or None
    except Exception:
        return None


def delete_photo_from_s3(url: str) -> bool:
    """Hard-delete the S3 object and all its versions.

    Returns True if deletion succeeded (or there was nothing to delete).
    Returns False only on a real S3 API failure — caller should log,
    not re-raise, so DB anonymisation can proceed.
    """
    key = _s3_key_from_url(url)
    if not key:
        return True  # nothing to delete

    if not settings.aws_access_key_id or not settings.aws_s3_bucket_name:
        logger.info(
            "s3_photo_delete: AWS creds or bucket not configured; skipping (dev env)"
        )
        return True

    try:
        import boto3

        s3 = boto3.client(
            "s3",
            aws_access_key_id=settings.aws_access_key_id,
            aws_secret_access_key=settings.aws_secret_access_key,
            region_name=settings.aws_s3_region,
        )
        bucket = settings.aws_s3_bucket_name

        # Gather all versions + delete markers for this exact key.
        # Prefix filter narrows the list; the `if v["Key"] == key` below
        # guards against prefix-matches that happen to share the start
        # (e.g., /rootstalk/foo.jpg vs /rootstalk/foo.jpg.backup.jpg).
        versions_resp = s3.list_object_versions(Bucket=bucket, Prefix=key)
        to_delete = []
        for v in (versions_resp.get("Versions", []) or []):
            if v.get("Key") == key:
                to_delete.append({"Key": key, "VersionId": v["VersionId"]})
        for m in (versions_resp.get("DeleteMarkers", []) or []):
            if m.get("Key") == key:
                to_delete.append({"Key": key, "VersionId": m["VersionId"]})

        if not to_delete:
            logger.info("s3_photo_delete: key=%s already gone (no versions)", key)
            return True

        s3.delete_objects(
            Bucket=bucket,
            Delete={"Objects": to_delete, "Quiet": True},
        )
        logger.info("s3_photo_delete: key=%s versions_removed=%d", key, len(to_delete))
        return True
    except Exception as e:
        logger.error("s3_photo_delete: failed for url=%s err=%s", url, e)
        return False
