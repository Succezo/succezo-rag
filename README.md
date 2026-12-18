# Succezo Enterprise RAG OS

**A local-first Python runtime for retrieval, knowledge graphs and grounded AI workflows.**

[Visit Succezo](https://succezo.com/) · [API guide](docs/API.md) · [Deployment](docs/DEPLOYMENT.md)

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-local%20storage-003B57?logo=sqlite&logoColor=white)

## Overview

Succezo RAG provides a standard-library Python HTTP service for document ingestion, retrieval, graph exploration and configurable AI workflows.

- Document processing and retrieval
- Knowledge graph and source tracking
- Tenant-aware access controls
- Connector, provider and workflow interfaces

## Quick start

Install the time zone database with `python -m pip install -r requirements.txt` for scheduled jobs on Windows and minimal containers. This enables named time zones such as `Asia/Kolkata` when the operating system lacks IANA data.

From the repository root, start the local service with Python 3.10 or later.

~~~bash
python -m api.server
~~~

The default address is `http://127.0.0.1:8890`. Set `RAGOS_PORT` and `RAGOS_DATA` to customize the port and data location. Named time zones require an available system timezone database or the optional `tzdata` package.

## Development

~~~bash
python -m unittest discover -s tests
python scripts/smoke_test.py
~~~

The smoke test uses a temporary data directory and a free local port. For named-timezone tests on systems without a timezone database, install the optional `tzdata` package.

## Explore

- [Advanced features](docs/ADVANCED.md)
- [Integrations](docs/INTEGRATIONS.md)
- [Security](docs/SECURITY.md)
- [Provider configuration](docs/PROVIDERS.md)

## Deployment

Review authentication, tenant configuration and storage settings before exposing the service. External providers and scale-out backends require additional configuration.

## License

No license file is included. Contact the project owner for reuse terms.
