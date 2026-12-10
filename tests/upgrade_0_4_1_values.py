"""Values in tests/upgrade_0_4_1.sql, shared by the script that makes it and the test that uses it.

No imports: the script runs against the 0.4.1 source, the test against the current one.
"""

MASTER_KEY = "upgrade-0-4-1-fixture-master-key-0123456789"
OPERATOR_TOKEN = "actci_upgrade041-operator-token-aaaaaaaaaaaaaaaaaaaaaa"
VIEWER_TOKEN = "actci_upgrade041-viewer-token-bbbbbbbbbbbbbbbbbbbbbbbb"
REVOKED_TOKEN = "actci_upgrade041-revoked-token-cccccccccccccccccccccc"
DEPLOY_SECRET = "s3cr3t-deploy-value-4c1f"
BRANCH_SECRET = "branch-only-api-token-77e2"
REPO_CREDENTIAL = "ghp_repoCredentialValue0000111122223333"
GIT_CREDENTIAL = "ghp_globalGitCredential9999888877776666"
GH_READ_TOKEN = "github_pat_READ_upgrade041_aaaaaaaaaaaaaaaaaa"
GH_STATUS_TOKEN = "github_pat_STATUS_upgrade041_bbbbbbbbbbbbbbbb"
WEBHOOK_SECRET = "whsec-upgrade041-0123456789abcdef"
