"""Vercel Serverless ASGI entrypoint exposing the FastAPI application."""

from backend.app import app

__all__ = ["app"]
