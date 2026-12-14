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
