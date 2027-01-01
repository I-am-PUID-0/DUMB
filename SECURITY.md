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

## Reviewing automated maintenance tickets

Keep scanner output private. The linked Actions run identifies the failed
check and, for published images, the exact platform digest. The tracking
issue is not a place to paste diagnostics. Leave it open for the next
successful scheduled check and maintenance reconciliation.

- Workflow audit: in a disposable, trusted checkout of the affected repository,
  run `SECURITY_DETAILS=1 bash scripts/security-checks.sh audit`. The scheduled
  scan uses a read-only GitHub token for advisory lookups. Without `GH_TOKEN`
  the local audit is offline. Never give a token to code from a fork.
- Image scan: use the Trivy version pinned in the
  [image scan workflow](.github/workflows/image-scan.yml). Set `ARCH` and
  `IMAGE` to the architecture and complete digest reference from the job
  summary, not a moving tag. This reads layers without starting the image.

  ```sh
  trivy image --image-src remote --platform "linux/$ARCH" \
    --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed "$IMAGE"
  ```

The first image pass has no inventory exclusions. Only when the sole finding
is a known pip vendor inventory attribution, with independently patched
installations in every expected environment, may the workflow run a second
pass on the same digest without the four vendor inventory files. It still
scans the installed code and package metadata. A failed confirmation, changed
inventory, actual affected installation or any other finding requires review.
