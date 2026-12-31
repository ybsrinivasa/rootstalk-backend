"""Shared S3 client factory with instance-role fallback.

Why this exists:
- Prod runs on AWS EC2 with an instance role attached (`rootstalk-ec2-role`).
- When no explicit credentials are provided, boto3 falls through its default
  credential chain → instance metadata → uses the role. This is the preferred
  path: no long-lived keys to leak, credentials auto-rotate every few hours.
- Local dev + staging still rely on `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`
  in `.env` for simplicity.
- Pitfall: passing `aws_access_key_id=""` as an explicit kwarg to boto3.client
  does NOT fall through — boto3 uses the empty string as the literal credential
  and gets `AuthorizationHeaderMalformed` from AWS. The kwargs must be ABSENT
  for the fallback chain to engage.

This helper handles both cases: builds the kwargs conditionally, so prod uses
the instance role and dev/staging keeps using the env-var keys.
"""
from __future__ import annotations

from typing import Any
import boto3

from app.config import settings


def s3_client() -> Any:
    """Return a boto3 S3 client. Uses explicit creds from settings if set,
    else falls through to the default credential chain (instance role, etc.)."""
    kwargs: dict[str, Any] = {"region_name": settings.aws_s3_region}
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        kwargs["aws_access_key_id"] = settings.aws_access_key_id
        kwargs["aws_secret_access_key"] = settings.aws_secret_access_key
    return boto3.client("s3", **kwargs)
