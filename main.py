"""API entrypoint: ``uvicorn main:app``. The code lives in app/main.py.

Kept at the root so the same command runs old and new images.
"""
from app.main import app  # noqa: F401
