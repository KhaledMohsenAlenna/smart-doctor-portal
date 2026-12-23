"""Gunicorn settings for the app container (gunicorn -c deployment/gunicorn.conf.py 'backend.app:create_app()')."""
import os

bind = os.environ.get("GUNICORN_BIND", "0.0.0.0:8000")
workers = int(os.environ.get("GUNICORN_WORKERS", 3))       # several processes: production requires Redis limits
threads = int(os.environ.get("GUNICORN_THREADS", 4))
timeout = int(os.environ.get("GUNICORN_TIMEOUT", 60))
accesslog = "-"
# %(U)s is the path WITHOUT the query string: e-mail/OTP link tokens (?token=...) never reach the access log.
access_log_format = '%(h)s "%(m)s %(U)s" %(s)s %(B)s %(L)ss rid=%({x-request-id}o)s'
forwarded_allow_ips = os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
