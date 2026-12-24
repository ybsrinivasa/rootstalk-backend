"""Shared slowapi Limiter instance.

Lives in its own module (NOT app/main.py) so route modules can import
the limiter without a circular dependency — app/main.py imports every
module's router, so any router importing from app/main would loop.

In-memory storage is fine for the current single-uvicorn-process
deployment. For multi-process / multi-host scaling, swap the default
storage with `storage_uri="redis://..."` using the existing Redis
instance (celery_broker_url points at it).
"""
from slowapi import Limiter
from slowapi.util import get_remote_address


limiter = Limiter(key_func=get_remote_address, default_limits=[])
