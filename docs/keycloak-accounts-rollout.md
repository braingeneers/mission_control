# Accounts console rollout

The accounts console uses the `braingeneers-web` Keycloak realm and CILogon.
The opt-in `keycloak-pilot` profile serves the console at
`accounts.braingeneers.gi.ucsc.edu` and retains the fixed response at
`auth-keycloak.braingeneers.gi.ucsc.edu`. The existing Auth0 routes continue
to use their current proxy.

For an existing deployment, see [full and guest access](#full-and-guest-access)
and the [opt-in GitHub pilot](#github-membership-pilot). The initial setup
below predates the Service Logs and token portal overlays. When recreating
the shared edge, always preserve the active [Keycloak overlay sequence](keycloak-pilot-rollout.md).

## Prepare Keycloak

In **Braingeneers Web → Clients → mission-control-web**, add this valid
redirect URI alongside the existing pilot callback. Keycloak continues
using the previously registered CILogon callback.

```text
https://accounts.braingeneers.gi.ucsc.edu/oauth2/callback
```

Create a top-level `lab-approvers` group and add the initial operator-approved
approver. The approver also needs existing `lab-web` membership. Record the
UUIDs of both groups from the group detail pages. Keep approver assignment
with the Keycloak operator.

Create a separate OpenID Connect client with ID `accounts-console`. Enable
**Client authentication** and **Service accounts roles**. Disable the
standard, implicit and direct-access-grant flows and turn off full scope.
Add the existing `kc-admin-api` client scope as **Default**. The service
account needs zero realm-management role assignments.

Enable [fine-grained admin permissions](https://www.keycloak.org/docs/26.8.2/server_admin/#_fine_grained_permissions)
in this web realm. In **Permissions**, create a positive **User** policy
named `accounts-console-service-user` with only the client service-account
user (normally `service-account-accounts-console`). Attach just that policy
to these scope permissions.

| Permission | Resource | Authorization scopes |
| --- | --- | --- |
| Accounts user directory | Users, all users in this web realm | `view`, `manage-group-membership` |
| Accounts managed membership | Groups, only `/lab-web` | `view`, `view-members`, `manage-membership` |
| Accounts approver lookup | Groups, only `/lab-approvers` | `view` |

Leave role assignment empty for initial testing. To enable a lab application
role later, map it to a dedicated Keycloak group, add that specific group to
the managed-membership permission, and add its UUID and display name to the
`roles` map in the console configuration. Operator groups retain separate
permissions.

### Prepare email invitations

Add `https://accounts.braingeneers.gi.ucsc.edu/invite/callback` to the
`mission-control-web` client's exact redirect URIs. Retain both
`/oauth2/callback` entries. The invitation exchanges its own authorization
code with PKCE and requests Keycloak's native `VERIFY_EMAIL` action.
The normal proxy keeps its verified-email and lab membership requirements.

In **Identity providers → CILogon → Mappers**, add **Username Template
Importer** with the **IMPORT** sync mode, target **LOCAL**, and template
`${ALIAS}-${UUID}`. Keycloak uses this local username for new accounts.
Keep the existing first-login flow and email trust settings, and retain
the linked CILogon identity. The mapper also handles identities such as
ORCID that supply a URI as the incoming username and omit profile fields.

In **Realm settings → User profile → username → Permissions**, set **Who
can edit** to **Admin** only. Preserve the existing view permissions and
validators. Keycloak enforces this permission during first sign-in review.
The general **Edit username** switch covers returning users.

Configure SMTP in **Braingeneers Web → Realm settings → Email** for
Keycloak's verification action. Use the existing internal relay
`notification-mail-relay` on port `25` with
`notifications@braingeneers.gi.ucsc.edu` as **From** and no SMTP
authentication, SSL, or STARTTLS on the trusted Compose network. This
supports native Keycloak email verification for invited users without a
verified upstream address. The console sends the actual invitation through
the existing Notification Service HTTP API on the shared network. No
Notification Service configuration change is required.

These settings belong to the web realm. The Keycloak proxy selects CILogon
directly at application sign-in. Administrators continue to use the native
Keycloak Admin Console.

### Enable the profile review theme

The `oauth2-broker` image includes the `braingeneers` login theme. For an
existing broker, pull the published image and recreate `oauth2-broker` in a
quiet window. Recreation briefly interrupts new Keycloak sign-ins.

```bash
git pull --ff-only &&
docker compose pull oauth2-broker &&
docker compose up -d --no-deps --pull never --force-recreate oauth2-broker
```

After web realm discovery returns HTTP 200 again, select **Braingeneers Web
→ Realm settings → Themes → Login theme → braingeneers** and save. Confirm
the username permission above before testing first sign-in with a fresh
CILogon account that needs to review its profile. The page should show the
lab logo, name and email fields, and the **Continue** button. Verify that
email verification still completes for an invitation. To switch back to
the stock screen, restore the previous **Login theme** selection.

## Prepare the console Secret

From a shell configured for the NRP cluster, enter both group UUIDs and the
`accounts-console` client credential from **Credentials**. The client secret
is read silently and goes directly to Kubernetes.

```bash
(
  set -euo pipefail
  read -rp 'lab-web group UUID: ' lab_group
  read -rp 'lab-approvers group UUID: ' approver_group
  groups_json=$(jq -nc --arg lab "$lab_group" --arg approver "$approver_group" \
    '{lab:$lab,approver:$approver,roles:{}}')
  read -rsp 'accounts-console client secret: ' client_secret
  printf '\n' >&2
  test -n "$client_secret"
  printf '%s' "$client_secret" |
    kubectl -n braingeneers create secret generic accounts-console \
      --from-file=client-secret=/dev/stdin --from-literal="groups.json=$groups_json"
)
```

On GI, recreate only `secret-fetcher` and check file presence. Confirm this
checkpoint before recreating the edge.

```bash
docker compose up -d --no-deps --force-recreate --wait secret-fetcher &&
docker compose exec -T secret-fetcher sh -ec '
  test -s /secrets/accounts-console/client-secret
  test -s /secrets/accounts-console/groups.json
'
```

## Activate and test

Use this section only for a **new, empty installation**. On the existing
GI pilot use [the Accounts restart](#activate-the-staged-github-pilot).
The one-time `init` command prepares the two service directories before
dropping privileges. It refuses to overwrite an existing database.
Recreate the shared
edge during a quiet window so it picks up the new vhost bind mount. Confirm
the currently running edge image matches the configured local image before
recreation. The new session cookie requires pilot users to sign in again.

```bash
git pull --ff-only &&
docker compose --profile keycloak-pilot pull accounts-console &&
docker compose --profile keycloak-pilot run --rm --no-deps -T --user 0:0 accounts-console python -m accounts_storage init &&
docker compose --profile keycloak-pilot up -d --no-deps --pull never --wait accounts-console &&
docker compose up -d --no-deps --pull never --force-recreate --wait service-proxy &&
docker compose --profile keycloak-pilot up -d --no-deps --pull never --force-recreate --wait oauth2-proxy-keycloak
```

Preview with pilot users. Visit the accounts hostname as a new full member
and as an eligible manager in separate clean sessions. Confirm the new
member can read the directory and only the manager can approve or remove
a verified CILogon test account. Check the activity entry and that a revoked test account
loses console access even with an earlier cookie. Recheck existing browser
and bearer paths after the edge recreation.

For an invitation and direct sign-in update on an already running preview,
confirm the realm settings above first. Pull the new console image and
recreate the console and Keycloak OAuth2 Proxy together in the operator's
maintenance window. The updated console listens on its dedicated alias
and loopback while it makes outbound requests on the shared network.
This update does not require a new nginx mount.

```bash
git pull --ff-only &&
docker compose --profile keycloak-pilot pull accounts-console &&
docker compose --profile keycloak-pilot up -d --no-deps --pull never --force-recreate --wait accounts-console &&
docker compose --profile keycloak-pilot up -d --no-deps --pull never --force-recreate --wait oauth2-proxy-keycloak
```

In a private window, confirm the applications redirect directly to CILogon.
Use an approved test recipient for **Invite by email**. Confirm the email
arrives, the link grants access after verified sign-in, the inviter and
recipient appear in the activity history, and the link cannot be reused.
Check a recipient whose identity provider omits verified email and confirm
the separate Keycloak verification email completes the invitation.
Pending invitations can be revoked and expire after seven days.
Notification Service returning `202` confirms queue acceptance.

If the invitation update needs rollback, restore the previous Compose and
Keycloak proxy configuration together and recreate only those two services.
Keep the audit volume and realm records for review.

Changes in the console apply to Keycloak. During the Auth0 rollback window,
mirror production access changes in Auth0 and confirm both sides before
switching ordinary routes. Use pilot accounts for the initial tests.
Keep the [Accounts database](#accounts-storage) when changing hosts.

To withdraw the preview:

```bash
docker compose --profile keycloak-pilot stop oauth2-proxy-keycloak accounts-console
```

To restore the original pilot, use the previous release's
`oauth2-proxy/keycloak.cfg` and pilot-only virtual host configuration, then
recreate that proxy. Keep the accounts audit volume and any Keycloak
membership evidence for review.

## Redeem an invitation with one email

New invitations use the original email link as mailbox proof after CILogon
sign-in. Accounts binds the invitation to the signed subject and invited
address. The broker verifies that the current CILogon session belongs to
that subject and the address still matches before marking it verified.
Accounts verifies the result, grants the lab group and starts a fresh
application session. Invitations previously sent as query-string links
continue to use native email verification.

The **Verify email** switch in **Braingeneers Web → Realm settings → Login**
must be off so Keycloak can return the signed identity before the mailbox
proof operation. Keep the OAuth2 Proxy verified email and group checks and
the CILogon email trust settings. The scoped Accounts service client
continues to use its existing Admin API audience.

Recreate the broker first so the mailbox-proof provider is ready before
Accounts issues the new links.

```bash
git pull --ff-only &&
docker compose --profile keycloak-pilot pull oauth2-broker accounts-console &&
docker compose up -d --no-deps --pull never --force-recreate oauth2-broker
```

After the web realm discovery endpoint responds again, recreate the pilot
proxy before Accounts so it accepts the invitation landing's POST.

```bash
docker compose --profile keycloak-pilot up -d --no-deps --pull never --force-recreate --wait oauth2-proxy-keycloak &&
docker compose --profile keycloak-pilot up -d --no-deps --pull never --force-recreate --wait accounts-console
```

Test with a fresh approved recipient whose email starts unverified. Open
the invitation, sign in through CILogon, and confirm that Accounts opens
with the correct user after the one email. Check the membership activity
and confirm the link is spent. Use an outstanding legacy invitation to
exercise native verification if available.

Keep the response header buffer in the Keycloak pilot vhost. OAuth2 Proxy
can send a split session across several `Set-Cookie` headers. If nginx
rejects those headers after the invitation is redeemed, check the
recorded membership before retrying. After the edge configuration is
loaded, start a new sign-in from the Accounts home page so the proxy
receives a fresh authorization code.

To switch new issuance and redemption back to Keycloak email verification
while keeping all sent links usable, recreate Accounts with
`ACCOUNTS_INVITATION_MAILBOX_PROOF` set to `false` and keep the updated proxy
configuration. Keep the Accounts audit volume during this operation.

```bash
docker compose -f docker-compose.yaml -f - --profile keycloak-pilot \
  up -d --no-deps --pull never --force-recreate --wait accounts-console <<'YAML'
services:
  accounts-console:
    environment:
      ACCOUNTS_INVITATION_MAILBOX_PROOF: "false"
YAML
```

## Delete a pending account

In **Awaiting approval**, an approver can open **Delete pending account**,
review the email address, and confirm. This removes the local Keycloak
profile and its CILogon link. The person can sign in through CILogon again
to start a fresh profile. Deletion invalidates outstanding Accounts
invitations bound to the same account or email.

The broker checks for current group and role assignments before deleting.
Accounts retains its audit history and protects anyone with a recorded
approval. Prior grants made directly in Keycloak may be absent from
Accounts history. Review the external record before removing such a profile.
**Remove access** continues to revoke a member's access while retaining
their account.

Deploy the broker update and wait for web realm discovery before recreating
Accounts. If the [one-email invitation release](#redeem-an-invitation-with-one-email)
still needs to be deployed, follow its full sequence, including the pilot
proxy recreation. Test with a disposable pending profile. Confirm that the
profile disappears, the deletion appears in **Access history**, and the same
CILogon identity can begin a fresh sign-in.

## Archive a former member

Remove the person's lab access and any remaining groups, then verify
that managed GitHub removals are complete before choosing
**Archive account**. The profile moves to **Deleted accounts**, available
to approvers, and is excluded from the regular directory and its counts.
The Keycloak profile, CILogon link, invitations, and access history are
retained. The revoked lab group remains the admission control in Keycloak.
Accounts blocks approval and invitation redemption while the profile is
archived.

In **Deleted accounts**, choose **Restore account** to return the profile
to **Awaiting approval**. Use **Approve access** separately if the person
should regain lab access.

Archiving is stored in Accounts access history. Retain the audit volume
across releases and follow the rollback notes below after using the new
membership levels.

## Full and guest access

**Full member** is the default for new approvals and email invitations.
Full members can use **My access** immediately. They can invite people and
manage access after one continuous calendar month as a full member. The
clock starts at approval or successful redemption, measured in UTC. A
January 31 approval matures on the last day of February at the same time.
**Guest** provides lab web access without the Accounts directory, management
or managed GitHub access. Neither waiting nor joining the approver group
turns a guest into a full member.

Existing members and older invitation links keep their prior rights.
Previously appointed `lab-approvers` retain management while unclassified.
Use the person's name to assign a level. Revoke or demote to clear both
tenure and the early exception. A fresh full grant starts a fresh month.
Use Accounts for changes. While the worker runs it also reviews full members
roughly every 30 minutes. External removal and reinstatement entirely
between checks may be invisible.

On GI, the operator can waive the wait for selected verified, admitted
accounts using exact email addresses or Keycloak user UUIDs. Replace the
example values. The selection is atomic and recorded in **Access history**.

```bash
docker compose --profile keycloak-pilot exec -T accounts-console \
  python -m accounts_admin allow-early --by david member@example.org second@example.org
```

Use `clear-early` in place of `allow-early` to restore the original clock.
The command rejects guests, unverified or withdrawn accounts, ambiguous
emails and unresolved changes. Selecting an unclassified member makes
them full without adding external services. The web interface cannot waive
the waiting period.

## GitHub membership pilot

GitHub is off in the base stack. A full invitation issued with GitHub
enabled includes the option to join `braingeneers`. The member enters a
username in **My access**, verifies it on GitHub, and accepts GitHub's
[invitation within seven days](https://docs.github.com/en/organizations/managing-membership-in-your-organization/inviting-users-to-join-your-organization).
GitHub currently grants [Write by default across the organization's repositories](https://docs.github.com/en/organizations/managing-user-access-to-your-organizations-repositories/managing-repository-roles/setting-base-permissions-for-an-organization).
The one-month delay applies to Accounts management only.

### Verify an existing organization owner

Use the admitted CILogon profile you intend to keep. Eligible managers
appointed to `lab-approvers`, including existing unclassified approvers,
can verify their own owner account if they have no other link or GitHub
grant. This path needs no early exception or membership approval.

1. Open [Accounts](https://accounts.braingeneers.gi.ucsc.edu/) → **My access**.
   Under **Link an existing owner account**, check the lab email, enter the
   GitHub username and select **Verify with GitHub**. Stop if the page offers
   **Connect GitHub** instead. That action starts the ordinary membership flow.
2. Sign in to the matching GitHub account. Accounts uses the public profile
   and checks the same numeric ID for an active direct owner role using a
   separate installation token restricted to **Members** read access.
3. Look for **Owner linked**, the verified username, numeric ID and time.
   The page refreshes briefly and also offers **Refresh status**. An incomplete
   check can be retried. An unconfirmed ID expires after ten minutes.

The link records the identity at verification time. It grants no permissions.
It stays with the same Accounts profile through subsequent role changes,
revocation and archive. Accounts will neither invite this ID nor manage
or remove its membership. Check the two events in **Access history** and
confirm the owner's role independently. Use a different consenting nonmember
for an explicitly approved invitation, cancellation, acceptance and removal test.

### Register the two applications

Use [organization settings](https://github.com/organizations/braingeneers/settings/profile)
→ **Developer settings**. Set both homepages to
`https://accounts.braingeneers.gi.ucsc.edu/`. Leave the Workflows App unchanged.

1. Create the [OAuth App](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/creating-an-oauth-app)
   **Braingeneers Accounts Login**. Use the exact authorization callback
   `https://accounts.braingeneers.gi.ucsc.edu/connect/github/callback`.
   Leave device flow off. Save its client ID and client secret privately.
   Accounts requests no scopes, verifies the public profile with a one-use
   browser flow and discards the access token.
2. Register the [GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app)
   **Braingeneers Accounts Membership**. Under organization permissions set
   **Members** to **Read and write**. Leave optional repository and account
   permissions off. Disable the webhook, omit user authorization, and leave
   callback and setup URLs empty. Select **Only on this account**.
   [Install it](https://docs.github.com/en/apps/using-github-apps/installing-your-own-github-app)
   on `braingeneers` and generate a private key. Record the numeric App ID
   and installation ID. A [private GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/making-a-github-app-public-or-private)
   cannot authenticate newcomers by itself.

### Credential and deployment checks

The two registrations share one Kubernetes Secret named `accounts-github` in
the `braingeneers` namespace on `nautilus`. Keep the
[administrator inventory](https://github.com/braingeneers/wiki/blob/main/shared/administrators.md#shared-secret-inventory)
in sync with the key names. Never put values in Git, chat, logs or SQLite.

| Key under `/secrets/accounts-github/` | File contents | Used by |
| --- | --- | --- |
| `oauth-client-id` | OAuth App client ID, one line | `accounts-console` |
| `oauth-client-secret` | OAuth App client secret, one line | `accounts-console` |
| `private-key.pem` | Membership App private key in PEM format | `accounts-github-worker` |

The public numeric App and installation IDs are in
`docker-compose.accounts-github.yaml`. Verify them after any reinstallation.
The worker also uses the existing `accounts-console` client and group files.
Both processes mount the shared `secrets` volume read-only. Other services
that mount it and users with namespace Secret access can also read these
credentials. The lab trusts those readers and the administrators of Keycloak,
the proxy, the Docker host and Accounts state.

For a **new namespace without the Secret**, create it from three private
files named as above. Skip this step for an existing Secret.

```bash
kubectl --context nautilus -n braingeneers create secret generic accounts-github \
  --from-file=oauth-client-id=/private/oauth-client-id \
  --from-file=oauth-client-secret=/private/oauth-client-secret \
  --from-file=private-key.pem=/private/private-key.pem
```

On GI, update the checkout, stage the common image and recreate only the
fetcher. It reads the namespace once at startup. Confirm the local
`secret-fetcher` image matches the running image before using `--pull never`.

```bash
git pull --ff-only &&
docker compose --profile keycloak-pilot pull accounts-console &&
docker compose up -d --no-deps --pull never --force-recreate --wait secret-fetcher
```

Fetcher health only signals that the download pass finished. Verify file
access as the service user without displaying any values.

```bash
docker compose exec -T --user 10001:10001 secret-fetcher sh -ec '
  for key in oauth-client-id oauth-client-secret private-key.pem; do
    file=/secrets/accounts-github/$key
    test -r "$file"
    test -s "$file"
  done
'
```

Staging leaves the pilot off. After a rotation, repeat the fetch and file
checks, recreate the affected consumers with the same overlays and verify
the new credential at the provider. File presence alone cannot establish
that a previous credential was replaced. Recreate both processes after a
change to the shared Accounts client or group settings.

### Accounts storage

The console and worker share `/local/accounts-console/audit.sqlite`.
Both run as UID 10001 and refuse to start with a missing database. The
console takes a SQLite online backup at startup and each UTC midnight.
It checks integrity and foreign keys, clears temporary GitHub sign-in proofs
from the copy and publishes a standalone file by atomic rename. A failed
snapshot leaves the prior slot intact and retries after five minutes.

The 30 files under `/replicated/accounts-console/` use the same UTC epoch
day modulo 30 as [PostgreSQL](../sql-db/README.md#backups-and-restore).
Choose `audit-rotation-NN.sqlite` by modification time. The existing
[nightly sync](../replicated-volume-backup/README.md) copies these files
off-host. They contain identities and access history. Keycloak's realm and
signing material live in its separate [broker database](keycloak-pilot-rollout.md).

To take an extra snapshot, run
`docker compose --profile keycloak-pilot exec -T accounts-console python -m accounts_storage backup`.
This refreshes today's slot. For recovery, stop both writers, preserve the
current directory and validate the selected snapshot on an isolated copy
with SQLite `PRAGMA integrity_check` and `PRAGMA foreign_key_check`.
Restore the standalone file into a clean `/local/accounts-console` directory
owned by 10001:10001 with directory mode 0700 and file mode 0600. Never
reuse journal or WAL files from a different database. Follow the
[reconciliation checks](#review-and-recovery) before restarting the worker.

### Activate the staged GitHub pilot

Run `dcrestart accounts` from the operator workstation after staging
and agreeing on the pilot account. Choose a quiet window for the **first**
update of the original GI pilot. Recreating
the shared edge briefly interrupts other sites. Avoid Accounts edits during
the move. The overlay also includes GitHub in **all new full
grants and invitations**. Hold those until the membership trial is approved.

The [restart script](../scripts/restart-accounts.py) also runs directly
from the GI checkout with `git pull --ff-only && python3 scripts/restart-accounts.py`.
It detects the original `accounts-console-state` mount. Only this initial
move activates the staged pilot automatically. On a fresh installation,
use `--activate-github` explicitly for the first activation.

First activation preserves the shared edge's running Compose file order
and checks both proxy images. The script pulls the common Accounts image
and checks the OAuth files, database integrity and unresolved changes as
the application user. A one-off `python -m github_worker --check`
verifies the pinned installation, organization ID `44212691`, invitation
visibility and read-only owner listing before service changes.

The script recreates only `oauth2-proxy-keycloak` and `service-proxy` before
checking that an anonymous HTTPS GET to `/connect/github/callback` returns
401 with no redirect and a `no-referrer` policy. For the original volume
it stops the sole writer, copies the database from the read-only legacy
mount, rechecks the copy and installs it only if the target is absent.
The original volume stays intact. The script then recreates
`accounts-console`, starts a single `accounts-github-worker` and checks the
callback again. Accounts adds the membership tables and invitation fields
at startup. Older invitations retain legacy access without GitHub.

Later `dcrestart accounts` updates the console and its running worker
together. It preserves the active overlay, leaves a paused worker stopped
and skips the proxies. Use Ctrl-C to leave the log stream.

If first activation is interrupted, inspect the containers, mounts and
database before retrying. With no local copy and the original volume still
attached, start the original console with `docker start <old-container-id>`
if stopped, then retry. If a verified local copy exists, keep the legacy
writer stopped. Confirm the old console has accepted no later writes and
that both proxy checks passed. For an interrupted first start only, finish
the missing consumers in order from the GI checkout. If the worker ever
ran, inspect its state and pending intent before enabling it again.

```bash
pilot=(docker compose --profile keycloak-pilot -f docker-compose.yaml -f docker-compose.accounts-github.yaml)
"${pilot[@]}" up -d --no-deps --pull never --wait accounts-console &&
"${pilot[@]}" up -d --no-deps --pull never --wait accounts-github-worker
```

Verify both sign-in paths, bearer access, Service Logs and the token portal
after the change. Worker health measures the loop. Use the
[owner test](#verify-an-existing-organization-owner) to check interactive
OAuth. Run `python -m github_worker --inventory` inside the worker for a
private roster comparison by verified numeric ID. Review unmatched members
and owners without inferring matches from usernames or email addresses.

### Review and recovery

Click a name to manage GitHub separately. Only an eligible manager also
appointed to `lab-approvers` may take over an existing ordinary direct
membership. Confirm the person's account and GitHub ID first. Owners,
indirect grants, ambiguous results and other people's invitations require
owner review. Leave service accounts under owner control. Unmanaged
membership can survive a lab revocation.

**Remove access** invalidates matching email links and queues withdrawal
of managed GitHub access. A successful lab change does not establish
GitHub removal. Check **Last checked**, access history and outstanding
invitations. **Removed** requires a fresh membership, invitation and
numeric roster check. GitHub's membership deletion endpoint addresses a
username, so avoid simultaneous external changes during offboarding.
If an owner independently removes and restores access between checks,
the GitHub API may not distinguish the restored grant. A confirmed or
ambiguous deletion followed by active membership goes to owner review.
After the owner clears residual access, **Check again** verifies absence.
For an unconfirmed Keycloak grant, review the flagged account and resolve
it explicitly. Cancelling an invitation cannot reverse a completed grant.

Use `python -m accounts_admin pause-github --by david` inside the console
to stop new connections and invitations while allowing removals and
already submitted operations to settle. New lab approvals during a pause
exclude GitHub. Review queued work and provider state before `resume-github`.
To withdraw the integration, stop the worker and recreate the console
**on the same image** without the GitHub overlay. Leave the protected proxy
paths in place. Keep the membership and audit volume. Older images cannot
interpret the owner states and may process a link as a managed grant.
Do not downgrade either process against this volume.

```bash
docker compose --profile keycloak-pilot -f docker-compose.yaml -f docker-compose.accounts-github.yaml \
  stop accounts-github-worker &&
docker compose --profile keycloak-pilot -f docker-compose.yaml \
  up -d --no-deps --pull never --force-recreate --wait accounts-console
```

Removal requests remain queued until the worker resumes. After restoring a
backup, keep the worker stopped. Compare the snapshot with Keycloak and a
fresh read-only inventory. Resolve stale intent and review pending removals
before enabling writes.
