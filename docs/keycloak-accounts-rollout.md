# Accounts console rollout

The accounts console uses the `braingeneers-web` Keycloak realm and CILogon.
The opt-in `keycloak-pilot` profile serves the console at
`accounts.braingeneers.gi.ucsc.edu` and retains the fixed response at
`auth-keycloak.braingeneers.gi.ucsc.edu`. The existing Auth0 routes continue
to use their current proxy.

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

Pull the published revision and console image first. Recreate the shared
edge during a quiet window so it picks up the new vhost bind mount. Confirm
the currently running edge image matches the configured local image before
recreation. The new session cookie requires pilot users to sign in again.

```bash
git pull --ff-only &&
docker compose --profile keycloak-pilot pull accounts-console &&
docker compose --profile keycloak-pilot up -d --no-deps --pull never --wait accounts-console &&
docker compose up -d --no-deps --pull never --force-recreate --wait service-proxy &&
docker compose --profile keycloak-pilot up -d --no-deps --pull never --force-recreate --wait oauth2-proxy-keycloak
```

Preview with pilot users. Visit the accounts hostname as a normal member
and as an approver in separate clean sessions. Confirm the member can read
the directory and only the approver can approve or remove a verified CILogon
test account. Check the activity entry and that a revoked test account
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
Membership history is local to the console's Docker volume. Include
`accounts-console-state` when moving the service to another host.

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
to start a fresh profile. Revoke an open invitation from **Invitations**
if you also need to cancel it.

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

Remove the person's lab access and any remaining groups before choosing
**Archive account**. The profile moves to **Deleted accounts**, available
to approvers, and is excluded from the regular directory and its counts.
The Keycloak profile, CILogon link, invitations, and access history are
retained. The revoked lab group remains the admission control in Keycloak.
Accounts blocks approval and invitation redemption while the profile is
archived.

In **Deleted accounts**, choose **Restore account** to return the profile
to **Awaiting approval**. Use **Approve access** separately if the person
should regain lab access.

Archiving is stored in Accounts access history. Recreate only
`accounts-console` and retain its audit volume. An earlier Accounts
release will show those inactive accounts in its ordinary directory, so
review archived profiles before approving access while on that release.
