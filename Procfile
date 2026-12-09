web: uvicorn anchorline.web.app:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --no-access-log
worker: python -m anchorline.worker
