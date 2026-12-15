package org.braingeneers.keycloak.mailbox;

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
import org.keycloak.events.admin.OperationType;
import org.keycloak.events.admin.ResourceType;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.models.RoleModel;
import org.keycloak.models.UserManager;
import org.keycloak.models.UserModel;
import org.keycloak.models.jpa.entities.FederatedIdentityEntity;
import org.keycloak.models.jpa.entities.UserEntity;
import org.keycloak.services.resources.admin.AdminAuth;
import org.keycloak.services.resources.admin.AdminEventBuilder;

import java.io.IOException;
import java.io.InputStream;
import java.util.List;

import static org.braingeneers.keycloak.mailbox.AccountsAdminRequests.isAccountsService;
import static org.braingeneers.keycloak.mailbox.AccountsAdminRequests.reject;

// The authenticated realm resource locator creates the request-specific instance.
@Provider
@Vetoed
public final class PendingAccountRemovalResource {
    private final KeycloakSession session;
    private final RealmModel realm;
    private final AdminAuth auth;
    private final AdminEventBuilder adminEvent;

    PendingAccountRemovalResource(KeycloakSession session, RealmModel realm, AdminAuth auth, AdminEventBuilder adminEvent) {
        this.session = session;
        this.realm = realm;
        this.auth = auth;
        this.adminEvent = adminEvent;
    }

    @POST
    @Path("")
    @Consumes(MediaType.APPLICATION_JSON)
    public Response removeAccount(InputStream body) {
        if (!isAccountsService(session, realm, auth)) {
            return reject(Response.Status.FORBIDDEN, "pending_account_removal_forbidden");
        }

        AccountsAdminRequests.Account target;
        try {
            target = readTarget(body);
        } catch (IOException invalid) {
            return reject(Response.Status.BAD_REQUEST, "invalid_pending_account_removal");
        }

        EntityManager entities = session.getProvider(JpaConnectionProvider.class).getEntityManager();
        // PostgreSQL FOR UPDATE also blocks a concurrent insert referencing this user's
        // foreign key. Hibernate's FOR NO KEY UPDATE would allow that insert.
        if (entities.createNativeQuery(
                        "select ID from USER_ENTITY where REALM_ID = :realm and ID = :subject for update")
                .setParameter("realm", realm.getId())
                .setParameter("subject", target.subject())
                .getResultList().isEmpty()) {
            return conflict();
        }
        UserEntity row = entities.find(UserEntity.class, target.subject());
        if (row == null || !row.isEnabled() || !target.email().equals(row.getEmail())
                || row.getFederationLink() != null || row.getServiceAccountClientLink() != null
                || !hasOnlyCILogonLink(entities, row) || hasMembershipOrRole(entities, row)) {
            return conflict();
        }

        UserModel account = session.users().getUserById(realm, target.subject());
        if (account == null || !account.isEnabled() || !target.email().equals(account.getEmail())
                || account.getFederationLink() != null || account.getServiceAccountClientLink() != null) {
            return conflict();
        }
        if (!new UserManager(session).removeUser(realm, account)) {
            session.getTransactionManager().setRollbackOnly();
            return conflict();
        }

        adminEvent.resource(ResourceType.USER).operation(OperationType.DELETE)
                .resourcePath("users", target.subject(), PendingAccountRemovalProviderFactory.ID).success();
        return Response.noContent().build();
    }

    private static boolean hasOnlyCILogonLink(EntityManager entities, UserEntity row) {
        List<FederatedIdentityEntity> links = entities
                .createNamedQuery("findFederatedIdentityByUser", FederatedIdentityEntity.class)
                .setParameter("user", row)
                .setMaxResults(2)
                .setLockMode(LockModeType.PESSIMISTIC_READ)
                .getResultList();
        if (links.size() != 1) {
            return false;
        }
        FederatedIdentityEntity link = links.getFirst();
        return "cilogon".equals(link.getIdentityProvider()) && link.getUserId() != null && !link.getUserId().isBlank();
    }

    private boolean hasMembershipOrRole(EntityManager entities, UserEntity row) {
        // Inspect stored mappings directly. Admin API visibility and model caches
        // must not hide a group membership or direct role from the removal guard.
        if (!entities.createQuery(
                        "select m.groupId from UserGroupMembershipEntity m where m.user = :user", String.class)
                .setParameter("user", row)
                .setMaxResults(1)
                .getResultList().isEmpty()) {
            return true;
        }
        RoleModel defaultRole = realm.getDefaultRole();
        return entities.createNamedQuery("userRoleMappingIds", String.class)
                .setParameter("user", row)
                .getResultList()
                .stream()
                .anyMatch(roleId -> defaultRole == null || !roleId.equals(defaultRole.getId()));
    }

    static AccountsAdminRequests.Account readTarget(InputStream body) throws IOException {
        return AccountsAdminRequests.readAccount(AccountsAdminRequests.readRequest(body, "subject", "email"));
    }

    private static Response conflict() {
        return reject(Response.Status.CONFLICT, "pending_account_removal_conflict");
    }
}
