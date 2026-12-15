package org.braingeneers.keycloak.mailbox;

import com.fasterxml.jackson.databind.JsonNode;
import jakarta.enterprise.inject.Vetoed;
import jakarta.persistence.EntityManager;
import jakarta.persistence.LockModeType;
import jakarta.ws.rs.Consumes;
import jakarta.ws.rs.POST;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.core.MediaType;
import jakarta.ws.rs.core.Response;
import jakarta.ws.rs.ext.Provider;
import org.keycloak.connections.jpa.JpaConnectionProvider;
import org.keycloak.events.Details;
import org.keycloak.events.admin.OperationType;
import org.keycloak.events.admin.ResourceType;
import org.keycloak.models.AuthenticatedClientSessionModel;
import org.keycloak.models.ClientModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.models.UserModel;
import org.keycloak.models.UserSessionModel;
import org.keycloak.models.jpa.entities.FederatedIdentityEntity;
import org.keycloak.models.jpa.entities.UserEntity;
import org.keycloak.services.managers.AuthenticationManager;
import org.keycloak.services.resources.admin.AdminAuth;
import org.keycloak.services.resources.admin.AdminEventBuilder;

import java.io.IOException;
import java.io.InputStream;
import java.util.List;
import java.util.regex.Pattern;

import static org.braingeneers.keycloak.mailbox.AccountsAdminRequests.isAccountsService;
import static org.braingeneers.keycloak.mailbox.AccountsAdminRequests.reject;

// The authenticated realm resource locator creates this instance with request-scoped state.
@Provider
@Vetoed
public final class MailboxProofResource {
    private static final String WEB_CLIENT = "mission-control-web";
    private static final String CILOGON = "cilogon";
    private static final Pattern SESSION_ID = Pattern.compile("[A-Za-z0-9_-]{1,128}");

    private final KeycloakSession session;
    private final RealmModel realm;
    private final AdminAuth auth;
    private final AdminEventBuilder adminEvent;

    MailboxProofResource(KeycloakSession session, RealmModel realm, AdminAuth auth, AdminEventBuilder adminEvent) {
        this.session = session;
        this.realm = realm;
        this.auth = auth;
        this.adminEvent = adminEvent;
    }

    @POST
    @Path("")
    @Consumes(MediaType.APPLICATION_JSON)
    public Response verifyEmail(InputStream body) {
        if (!isAccountsService(session, realm, auth)) {
            return reject(Response.Status.FORBIDDEN, "mailbox_proof_forbidden");
        }

        Mailbox proof;
        try {
            proof = readMailbox(body);
        } catch (IOException invalid) {
            return reject(Response.Status.BAD_REQUEST, "invalid_mailbox_proof");
        }

        // Lock the local database row before comparing the address. A UserModel can
        // come from the cache, and the pinned JPA entity has no optimistic version.
        EntityManager entities = session.getProvider(JpaConnectionProvider.class).getEntityManager();
        UserEntity row = entities.createQuery(
                        "select u from UserEntity u where u.realmId = :realm and u.id = :subject", UserEntity.class)
                .setParameter("realm", realm.getId())
                .setParameter("subject", proof.subject())
                .setLockMode(LockModeType.PESSIMISTIC_WRITE)
                .getSingleResultOrNull();
        if (row == null || !row.isEnabled()
                || row.getServiceAccountClientLink() != null || !proof.email().equals(row.getEmail())) {
            return reject(Response.Status.CONFLICT, "mailbox_proof_mismatch");
        }

        List<FederatedIdentityEntity> links = entities
                .createNamedQuery("findFederatedIdentityByUserAndProvider", FederatedIdentityEntity.class)
                .setParameter("user", row)
                .setParameter("identityProvider", CILOGON)
                .setLockMode(LockModeType.PESSIMISTIC_READ)
                .getResultList();
        UserModel account = session.users().getUserById(realm, proof.subject());
        if (account == null || !account.isEnabled() || !proof.email().equals(account.getEmail())
                || account.isEmailVerified() != row.isEmailVerified()
                || links.size() != 1 || !isCurrentCILogonSession(proof, links.getFirst())) {
            return reject(Response.Status.CONFLICT, "mailbox_proof_mismatch");
        }

        if (!account.isEmailVerified()) {
            // Update through Keycloak's model so normal user-cache invalidation runs.
            account.setEmailVerified(true);
            if (!row.isEmailVerified()) {
                throw new IllegalStateException("Mailbox proof did not update the locked account");
            }
            adminEvent.resource(ResourceType.USER).operation(OperationType.UPDATE)
                    .resourcePath("users", account.getId(), MailboxProofProviderFactory.ID).success();
        }
        return Response.noContent().build();
    }

    private boolean isCurrentCILogonSession(Mailbox proof, FederatedIdentityEntity link) {
        UserSessionModel login = session.sessions().getUserSession(realm, proof.sessionId());
        ClientModel web = realm.getClientByClientId(WEB_CLIENT);
        if (link.getUserId() == null || link.getUserId().isBlank() || login == null || web == null || !web.isEnabled()
                || login.getState() != UserSessionModel.State.LOGGED_IN || login.isOffline()
                || login.getUser() == null || !proof.subject().equals(login.getUser().getId())
                || !CILOGON.equals(login.getNote(Details.IDENTITY_PROVIDER))
                || !(CILOGON + "." + link.getUserId()).equals(login.getBrokerUserId())
                || !AuthenticationManager.isSessionValid(realm, login)) {
            return false;
        }
        AuthenticatedClientSessionModel browser = login.getAuthenticatedClientSessionByClient(web.getId());
        return AuthenticationManager.isClientSessionValid(realm, web, login, browser);
    }

    static Mailbox readMailbox(InputStream body) throws IOException {
        JsonNode document = AccountsAdminRequests.readRequest(body, "subject", "email", "session");
        AccountsAdminRequests.Account account = AccountsAdminRequests.readAccount(document);
        String sessionId = document.path("session").textValue();
        if (!SESSION_ID.matcher(sessionId).matches()) {
            throw new IOException("Invalid mailbox proof session");
        }
        return new Mailbox(account.subject(), account.email(), sessionId);
    }

    record Mailbox(String subject, String email, String sessionId) {}
}
