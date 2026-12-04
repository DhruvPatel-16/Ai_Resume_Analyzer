"""
Vercel Serverless Function entry point for FastAPI backend.
"""
import os
import sys

# Ensure repository root is on sys.path so 'backend' package imports work cleanly
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from backend.app.main import app as resume_api

# Expose an explicit module-level ASGI entrypoint for the Vercel builder.
app = resume_api
