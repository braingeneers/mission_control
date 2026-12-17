# Self-Hosted OIDC Broker

This folder contains the MCP-first OIDC broker artifacts that live in
`mission_control`.

Scope boundary:

- host: `oauth2.braingeneers.gi.ucsc.edu`
- product: `Keycloak`
- upstream human identity provider: `CILogon`
- MCP realm: `braingeneers`
- Web pilot realm: `braingeneers-web`

The web pilot uses an isolated OAuth2 Proxy hostname while the ordinary
browser paths use Auth0. Follow the [web sign-in pilot runbook](../docs/keycloak-pilot-rollout.md)
and its [realm import](braingeneers-web-realm.json) for web setup.
The MCP bootstrap below is for the existing `braingeneers` realm.

## Why This Exists

Braingeneers wants MCP clients to authenticate against an authorization server
we control, instead of depending on Auth0-specific third-party app behavior.

This broker gives us:

- one Braingeneers-controlled OAuth/OIDC issuer for MCP now and broader
  Braingeneers identity work later
- one CILogon-facing confidential client instead of direct CILogon registration
  for every MCP client
- a public bridge client that `braingeneerspy` can use through device flow
- Dynamic Client Registration support under our control for future experiments
- reusable infrastructure for future non-MCP workloads, without changing the web
  stack yet

## Service Layout

`docker-compose.yaml` defines two services:

- `oauth2-broker-db`
  - `postgres:16-alpine`
  - persistent data volume: `oauth2-broker-db-data`
- `oauth2-broker`
  - digest-pinned Braingeneers broker image based on Keycloak `26.8.2-3`
  - public host: `https://oauth2.braingeneers.gi.ucsc.edu`
  - internal port: `8080`

The nginx override in
`service-proxy/oauth2.braingeneers.gi.ucsc.edu` disables the existing
`oauth2-proxy` browser-session enforcement for this host.

The image adds the lab's [web realm login theme](../docs/keycloak-accounts-rollout.md#enable-the-profile-review-theme).
The theme extends `keycloak.v2` and customizes its first-broker-login profile
review. When upgrading Keycloak, retest this screen with an upstream identity
that needs to complete its profile.

The image also builds the Accounts invitation mailbox-proof provider
against the bundled Keycloak version. Its Admin API operation accepts only
the web realm's Accounts service identity and verifies only the matching
address for the subject of an active CILogon browser-client session. The
Accounts invitation ledger supplies mailbox possession and approval evidence.
See the [invitation rollout](../docs/keycloak-accounts-rollout.md#redeem-an-invitation-with-one-email)
for deployment order and rollback.

The same image provides [pending account deletion](../docs/keycloak-accounts-rollout.md#delete-a-pending-account).
It accepts requests from the Accounts service identity and checks the
current email, CILogon link, and stored group and role assignments before
removing a local profile. Accounts separately protects its approval history.

## Web realm maintenance

Each administrator workstation uses an individual confidential service
client with **Signed JWT** authentication. Register the public key in
Keycloak and keep the private key owner-only on the workstation. The
maintenance client can inspect login settings and change the login theme
or who can edit the generated username. Writes require an explicit current
value and enabled Keycloak admin event storage. Each event records the
client, service account, setting and change. Keep bootstrap access limited
to the operator's enrollment window.

In the **Braingeneers Web** realm, open **Realm settings → Events**. In
**Admin events settings**, turn on **Save events** and save the settings.
The operator enables the existing bootstrap client for enrollment. Run
the following from the workstation where the owner-only bootstrap secret
and public key have already been prepared. Choose an individual client
ID in place of `mission-control-maintenance-workstation`.

```bash
python3 oauth2-broker/provision-keycloak-maintenance.py \
  --client-id mission-control-maintenance-workstation
python3 oauth2-broker/keycloak-maintenance.py \
  --client-id mission-control-maintenance-workstation check
```

Run the check against a broker with the maintenance provider deployed.
After enrollment, verify the signed client can read the web-realm login
settings and disable the bootstrap client. Run the signed check again
afterwards to confirm the workstation can authenticate independently.
Leave bootstrap disabled for routine maintenance. Revoke standing access
by disabling the individual maintenance client. Enroll a new client and
key before disabling the old one when rotating a workstation credential.

Use `keycloak-maintenance.py --client-id <client-id> show` to inspect the
current values before proposing a change. The script reads
`~/.ssh/keycloak-web-maintenance.pem` by default. Its help describes the
two write commands and their explicit `--expected` and `--value` inputs.
Review the exact operation before applying it on the hosted realm. Avoid
editing the same login settings in the built-in Admin Console during a
maintenance update. The Keycloak console remains the recovery path where
the action needs broader authority.

The invitation session check is available when the broker image is loaded.
In the web realm, duplicate the CILogon provider's current first-login
flow and add **Check the Accounts invitation session** as its first
required execution. Select the copy as CILogon's first-login flow and keep
the original for rollback. This check applies to the Accounts invitation
callback. If the browser is attached to a different Keycloak account, it
asks the recipient to retry in a fresh browser session before a local
profile is created.

## Service Logs machine-token pilot

At the approved pilot checkpoint, import the
[Service Logs canary client](clients/service-logs-machine-canary.json) into
**Braingeneers Web** as a new client. The definition starts disabled. Add
the client's generated service-account user to `/lab-machine`, creating
that group if needed. Check the membership on the service-account user
before enabling the client. The client uses its own generated secret.
Keep that secret in the workload credential store or an owner-only
file for the one-workload trial.

The client issues a two-minute access token for the
`mission-control-machine` audience. Each renewal uses another
client-credentials grant. Keycloak automatically assigns its built-in
`service_account` scope for workload claims. Keep the other client
scopes unassigned. [Keycloak service-account scope](https://www.keycloak.org/docs/latest/upgrading/index.html#_migrating_to_26_1_3).

Check the signed audience, workload subject
and `/lab-machine` claim before enabling the Service Logs machine route.
Disabling the client stops new issuance. The browser-only Service Logs
rollback removes the machine route immediately while already issued
tokens age out. [Keycloak service accounts](https://www.keycloak.org/docs/latest/server_admin/index.html#_service_accounts).

## Secret Files

Create a Kubernetes secret named `oauth2-broker` that provides:

- `oauth2-broker.env`
- `oauth2-broker-db.env`

Reference templates:

- `oauth2-broker.env.template`
- `oauth2-broker-db.env.template`

The `secret-fetcher` service will place those files at:

- `/secrets/oauth2-broker/oauth2-broker.env`
- `/secrets/oauth2-broker/oauth2-broker-db.env`

## Bootstrap Order

1. Reserve DNS for `oauth2.braingeneers.gi.ucsc.edu`.
2. Create the `oauth2-broker` Kubernetes secret with the env files above.
3. Start:
   - `oauth2-broker-db`
   - `oauth2-broker`
4. Log into Keycloak and create realm `braingeneers`.
5. Configure Keycloak to broker upstream login to CILogon.
6. Ask CILogon support to add the new Keycloak broker callback:
   - `https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers/broker/cilogon/endpoint`
7. Configure the `braingeneerspy-bridge` client, MCP audience scopes, and realm
   roles as documented in `keycloak-bootstrap.md`.
8. Point `integrated-system-mcp` at the new issuer only after public metadata
   and token issuance are verified end to end.

## First MCP Realm Contract

Initial realm name:

- `braingeneers`

Initial issuer shape:

- issuer:
  - `https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers`
- JWKS:
  - `https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers/protocol/openid-connect/certs`

Initial protected resource audience for the current service:

- `https://integrated-system-mcp.braingeneers.gi.ucsc.edu/`

Recommended first claim mapping for MCP:

- `MCP_AUTH_ROLE_CLAIM=realm_access.roles`
- `MCP_ALLOWED_ROLES=mcp`

Recommended first human-user bridge client:

- client id:
  - `braingeneerspy-bridge`
- client type:
  - public
- primary user flow:
  - OAuth 2.0 Device Authorization Grant
- required requested scopes:
  - `openid profile email offline_access mcp:tools mcp:resources mcp:prompts`

If the first pilot prefers identity-only tokens and YAML IAM, leave Keycloak
role assignment empty and configure:

- `MCP_ALLOWED_ROLES=""`
- `MCP_AUTH_ROLE_CLAIM=""`

## Known Product Constraint

Keycloak is a good fit here because it supports identity brokering and Dynamic
Client Registration, but its current MCP guidance is not perfect:

- Keycloak currently documents full support for the MCP authorization draft
  dated `2025-03-26`
- later MCP auth revisions rely on OAuth Resource Indicators (`resource`
  parameter), which Keycloak does not yet fully support as a broker-issued
  token feature

For the Braingeneers MCP pilot, the practical mitigation is:

- use audience-mapped client scopes for the MCP resource
- validate against real clients early
- be prepared to revisit the broker product if a target client requires stricter
  RFC 8707 behavior than Keycloak currently provides

## Files In This Folder

- `README.md`
  - high-level service and rollout notes
- `oauth2-broker.env.template`
  - Keycloak environment variables expected in the Kubernetes secret
- `oauth2-broker-db.env.template`
  - Postgres environment variables expected in the Kubernetes secret
- `keycloak-bootstrap.md`
  - exact operator bootstrap checklist for the first MCP realm
