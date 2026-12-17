# Integration Tests

This directory contains integration tests that make real API calls against the Teams Bot Framework service.

## Prerequisites

- Python >= 3.11
- UV installed
- A `.env.botid-prod` file with valid credentials (see `.env.example`)

## Setup

```bash
# From repo root — install all deps including integration group
uv sync --all-packages --group dev --group integration
```

## Running Tests

```bash
# From repo root — load env and run
set -a; source tests/integration/.env.botid-prod; set +a
pytest tests/integration -v

# Run a specific test file
pytest tests/integration/test_activities.py -v

# Run a specific test
pytest tests/integration -k "test_create_activity" -v

# The files tests need no credentials or env file
pytest tests/integration/test_files.py -v

# The agentic files tests check which route a file is read through. They
# need the app's AZURE_CLIENT_ID, AZURE_CLIENT_SECRET and AZURE_TENANT_ID,
# and TEST_AGENTIC_APP_ID and TEST_AGENTIC_USER_ID, and skip without them.
pytest tests/integration/test_files_agentic.py -v

# The SharePoint token test gets a real SharePoint token from the app's
# certificate or federated identity credential. It needs TEST_SHAREPOINT_ROOT,
# AZURE_CLIENT_ID, AZURE_TENANT_ID, and one of CLIENT_CERTIFICATE_PATH,
# CLIENT_CERTIFICATE_BASE64 or MANAGED_IDENTITY_CLIENT_ID, and skips without them.
# Its agentic app instance test gets the agentic app instance's own token with the
# app's credentials. It needs TEST_SHAREPOINT_ROOT, the app's
# AZURE_CLIENT_ID and AZURE_CLIENT_SECRET, AZURE_TENANT_ID and
# TEST_AGENTIC_APP_ID instead.
pytest tests/integration/test_files_sharepoint_token.py -v
```

## Architecture

- **`conftest.py`** — Per-test fixture that creates a fresh credential and API client on each test's event loop. Config and member lists are cached at module level to avoid repeated API calls.
- Tests are async (`pytest-asyncio` with `asyncio_mode = "auto"`).
- **`test_files.py`** — Downloads from Graph URLs that stand in for Teams download URLs, with no token or a placeholder one, to check the byte fetch and error mapping against a live service. Three more run a bot turn through a real app whose token function returns fake SharePoint tokens, with the app's credential settings cleared from the environment. They check that a token issued for a client secret is never sent: a pre-authorized download URL is fetched without it, and a download URL that isn't pre-authorized stops with `FileSharePointTokenError` before any request. A token issued for a certificate is sent. It doesn't use the fixture. It isn't end-to-end file receive.
- **`test_files_agentic.py`** — Checks which route a file is read through. On an agentic user's turn it is read through Graph `/shares` via its content URL in personal, group chat, and channel scope, a bot card's download URL is left unread, and no SharePoint token is asked for; a file with no content URL fails before any request. An agentic user's turn missing its IDs fails before any request, and an agentic app instance with no user gets no Graph credential. Through a real app with the app's credentials: on the agentic user's turn the file is read through Graph, a sharing link Graph refuses falling back to the content URL, and on a bot's or an agentic app instance's turn a file with no download URL is not listed and no request is sent. On a bot's turn with no SharePoint credential, the file's real SharePoint download URL from Graph is read without a token. The real-app tests skip when `TEST_GRAPH_BASEURL` names a Graph other than public Graph. Besides the agentic user, it needs a Graph token that can write files, so it can upload its own file, or `TEST_FILE_CONTENT_URL` set to a file already shared with the agentic user. `TEST_GRAPH_DRIVE_ID` and `TEST_GRAPH_BASEURL` are optional. Without a file, its tests skip with the reason. It doesn't use the fixture. It isn't end-to-end file receive.
- **`test_files_sharepoint_token.py`** — Gets a real SharePoint token with the credential the download helper uses on a bot turn, from the app's certificate, federated identity credential, or managed identity. It checks that the token is for the SharePoint host and in the app's tenant. It reads the token's claims itself and never logs the token. It needs `TEST_SHAREPOINT_ROOT`, `AZURE_CLIENT_ID` and `AZURE_TENANT_ID`, and one of `CLIENT_CERTIFICATE_PATH`, `CLIENT_CERTIFICATE_BASE64` or `MANAGED_IDENTITY_CLIENT_ID`, and skips without them. A second test gets an agentic app instance's own SharePoint token and checks that it's issued to the agentic app instance, not the bot, and that the bot's token is never asked for. It's requested with the app's credentials, so it needs `TEST_SHAREPOINT_ROOT`, the app's `AZURE_CLIENT_ID` and `AZURE_CLIENT_SECRET`, `AZURE_TENANT_ID` and `TEST_AGENTIC_APP_ID`. It doesn't download a file or use the fixture.

## Known Limitations

- **AgenticIdentity**: Reactions and paged members are not supported.
- **Canary ring**: Reactions return 404, paged members return empty.
- **Throttling**: Member caching prevents 429s but full-suite runs may still hit rate limits.

## Cross-SDK Runbook

For provisioning, secret rotation, and troubleshooting:

👉 [Integration Test Runbook](https://dev.azure.com/DomoreexpGithub/Github_Pipelines/_wiki/wikis/Github%20Pipelines%20Wiki/1/Teams-SDK-Integration-Test-Runbook) (internal only)
