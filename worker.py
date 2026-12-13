"""Worker entrypoint: ``python worker.py``. The code lives in app/worker.py.

Kept at the root so the same command runs old and new images.
"""
from app.worker import worker_loop

if __name__ == "__main__":
    worker_loop()
