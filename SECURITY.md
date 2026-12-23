# Security Policy

## Supported Versions

| Version/Branch | Supported |
| --- | --- |
| `master` | Yes |
| `dev` | Best effort |
| Older branches/tags | No |

## Reporting a Vulnerability

Please do not open public issues for security reports.

Use GitHub's private reporting flow:
1. Open the repository Security tab.
2. Click **Report a vulnerability**.
3. Include reproduction steps, impact, and affected version/branch.

If private reporting is unavailable, contact a maintainer directly and share details privately.

## Response Targets

- Initial triage response: within 7 days.
- Status update after validation: within 14 days.
- Fix timeline depends on severity, exploitability, and release risk.

## Scope

This policy covers the DUMB backend codebase and repository workflows. Related projects (like `dmbdb`) may have separate policies.

## External Arr connection storage

External Arr API keys are retained in the controller's private
setup input files under `/config/.dumb-setup`. DUMB validates the directory as
controller-owned with mode `0700` and writes each setup record atomically with
mode `0600`; these files are not encrypted at rest. The active external-service
registry stores only stable IDs and references to those existing private setup
records, so it does not duplicate API keys.

The external Arr status endpoint performs read-only system-status requests to
the previously registered endpoint through DUMB's bounded API client. It does
not accept a URL from the browser and does not return the endpoint, API key,
response body, or raw connection error. Stable IDs that contain their API key
are rejected because the ID is included in the dashboard response. Disconnecting
an external service removes DUMB's local registry reference only; it does not
contact or change the remote installation.
