# AWS Lightsail deployment

This Compose definition is for the single-server AWS deployment. It starts the
web/API application, PostgreSQL, Redis, Celery workers, RadSec, and the
privileged SoftEther SSTP relay on one Lightsail instance.

The deployment process creates a server-only `.env` from the approved local
environment file and appends AWS-specific values. Do not commit that file.

Public ports are limited to HTTP (80), HTTPS (443), RadSec (2083), and SSTP
(4443). PostgreSQL, Redis, and the RouterOS API relay ports remain private.
