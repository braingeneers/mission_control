package org.braingeneers.keycloak.mailbox;

import com.fasterxml.jackson.databind.JsonNode;
import jakarta.enterprise.inject.Vetoed;
import jakarta.ws.rs.Consumes;
import jakarta.ws.rs.GET;
import jakarta.ws.rs.POST;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.Produces;
import jakarta.ws.rs.core.MediaType;
import jakarta.ws.rs.core.Response;
import jakarta.ws.rs.ext.Provider;
import org.keycloak.authentication.authenticators.client.JWTClientAuthenticator;
import org.keycloak.connections.jpa.JpaConnectionProvider;
import org.keycloak.events.admin.OperationType;
import org.keycloak.events.admin.ResourceType;
import org.keycloak.models.ClientModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.models.RoleModel;
import org.keycloak.models.UserModel;
import org.keycloak.models.cache.CachedRealmModel;
import org.keycloak.models.jpa.entities.RealmEntity;
import org.keycloak.representations.AccessToken;
import org.keycloak.representations.userprofile.config.UPAttribute;
import org.keycloak.representations.userprofile.config.UPAttributePermissions;
import org.keycloak.representations.userprofile.config.UPConfig;
import org.keycloak.services.resources.admin.AdminAuth;
import org.keycloak.services.resources.admin.AdminEventBuilder;
import org.keycloak.userprofile.UserProfileProvider;

import java.io.IOException;
import java.io.InputStream;
import java.util.HashSet;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.TreeSet;

import static org.braingeneers.keycloak.mailbox.AccountsAdminRequests.isWebRealmService;
import static org.braingeneers.keycloak.mailbox.AccountsAdminRequests.reject;

@Provider
@Vetoed
@Produces(MediaType.APPLICATION_JSON)
public final class MaintenanceResource {
    private static final String ROLE = "mission-control-maintenance";
    private static final Set<String> THEMES = Set.of("", "braingeneers", "keycloak", "keycloak.v2");
    private static final Map<String, Set<String>> USERNAME_EDIT_ROLES = Map.of(
            "admin-only", Set.of("admin"),
            "admin-and-user", Set.of("admin", "user"));

    private final KeycloakSession session;
    private final RealmModel realm;
    private final AdminAuth auth;
    private final AdminEventBuilder adminEvent;

    MaintenanceResource(KeycloakSession session, RealmModel realm, AdminAuth auth, AdminEventBuilder adminEvent) {
        this.session = session;
        this.realm = realm;
        this.auth = auth;
        this.adminEvent = adminEvent;
    }

    @GET
    @Path("/login-settings")
    public Response loginSettings() {
        if (!isMaintainer()) {
            return reject(Response.Status.FORBIDDEN, "maintenance_forbidden");
        }
        UPAttributePermissions permissions = usernamePermissions(profileProvider().getConfiguration());
        if (permissions == null) {
            return reject(Response.Status.CONFLICT, "username_policy_missing");
        }
        return Response.ok(Map.of(
                "loginTheme", Objects.requireNonNullElse(realm.getLoginTheme(), ""),
                "usernameEditRoles", new TreeSet<>(permissions.getEdit()),
                "adminEventsEnabled", realm.isAdminEventsEnabled())).build();
    }

    @POST
    @Path("/login-theme")
    @Consumes(MediaType.APPLICATION_JSON)
    public Response updateLoginTheme(InputStream body) {
        if (!isMaintainer()) {
            return reject(Response.Status.FORBIDDEN, "maintenance_forbidden");
        }
        Change change;
        try {
            change = readChange(body);
        } catch (IOException invalid) {
            return reject(Response.Status.BAD_REQUEST, "invalid_maintenance_request");
        }
        if (!THEMES.contains(change.expected()) || !THEMES.contains(change.value())) {
            return reject(Response.Status.BAD_REQUEST, "invalid_login_theme");
        }
        lockMaintenanceWrites();
        if (!realm.isAdminEventsEnabled()) {
            return reject(Response.Status.CONFLICT, "maintenance_audit_disabled");
        }
        if (!change.expected().equals(Objects.requireNonNullElse(realm.getLoginTheme(), ""))) {
            return reject(Response.Status.CONFLICT, "login_settings_changed");
        }
        if (!change.expected().equals(change.value())) {
            realm.setLoginTheme(change.value().isEmpty() ? null : change.value());
            recordChange(ResourceType.REALM, "login-theme", change);
        }
        return Response.noContent().build();
    }

    @POST
    @Path("/username-edit")
    @Consumes(MediaType.APPLICATION_JSON)
    public Response updateUsernameEdit(InputStream body) {
        if (!isMaintainer()) {
            return reject(Response.Status.FORBIDDEN, "maintenance_forbidden");
        }
        Change change;
        try {
            change = readChange(body);
        } catch (IOException invalid) {
            return reject(Response.Status.BAD_REQUEST, "invalid_maintenance_request");
        }
        Set<String> expected = USERNAME_EDIT_ROLES.get(change.expected());
        Set<String> roles = USERNAME_EDIT_ROLES.get(change.value());
        if (expected == null || roles == null) {
            return reject(Response.Status.BAD_REQUEST, "invalid_username_policy");
        }
        lockMaintenanceWrites();
        if (!realm.isAdminEventsEnabled()) {
            return reject(Response.Status.CONFLICT, "maintenance_audit_disabled");
        }
        UserProfileProvider provider = profileProvider();
        UPConfig profile = provider.getConfiguration();
        UPAttributePermissions permissions = usernamePermissions(profile);
        if (permissions == null || !expected.equals(permissions.getEdit())) {
            return reject(Response.Status.CONFLICT, "login_settings_changed");
        }
        if (!expected.equals(roles)) {
            permissions.setEdit(new HashSet<>(roles));
            provider.setConfiguration(profile);
            recordChange(ResourceType.USER_PROFILE, "username-edit", change);
        }
        return Response.noContent().build();
    }

    private boolean isMaintainer() {
        if (!isWebRealmService(session, realm, auth)) {
            return false;
        }
        ClientModel client = auth.getClient();
        RoleModel role = realm.getRole(ROLE);
        AccessToken.Access realmAccess = auth.getToken().getRealmAccess();
        return client.getClientId().startsWith(ROLE + "-")
                && JWTClientAuthenticator.PROVIDER_ID.equals(client.getClientAuthenticatorType())
                && !client.isStandardFlowEnabled() && !client.isDirectAccessGrantsEnabled()
                && !client.isImplicitFlowEnabled() && !client.isFullScopeAllowed()
                && role != null && realmAccess != null && realmAccess.isUserInRole(ROLE)
                && auth.getUser().getRealmRoleMappingsStream().anyMatch(mapping -> mapping.getId().equals(role.getId()));
    }

    private void lockMaintenanceWrites() {
        var entities = session.getProvider(JpaConnectionProvider.class).getEntityManager();
        // Serialize updates from this extension before reading the current setting.
        entities.createNativeQuery("select ID from REALM where ID = :realm for update")
                .setParameter("realm", realm.getId())
                .getSingleResult();
        entities.refresh(entities.find(RealmEntity.class, realm.getId()));
        if (realm instanceof CachedRealmModel cached) {
            cached.getDelegateForUpdate();
        }
    }

    private UserProfileProvider profileProvider() {
        return session.getProvider(UserProfileProvider.class);
    }

    private static UPAttributePermissions usernamePermissions(UPConfig profile) {
        UPAttribute username = profile.getAttribute(UserModel.USERNAME);
        return username == null ? null : username.getPermissions();
    }

    private void recordChange(ResourceType type, String setting, Change change) {
        adminEvent.resource(type).operation(OperationType.UPDATE)
                .resourcePath(MaintenanceProviderFactory.ID, setting)
                .detail("previous", auditValue(change.expected()))
                .detail("value", auditValue(change.value()))
                .success();
    }

    private static String auditValue(String value) {
        return value.isEmpty() ? "(realm default)" : value;
    }

    private static Change readChange(InputStream body) throws IOException {
        JsonNode data = AccountsAdminRequests.readRequest(body, "expected", "value");
        return new Change(data.get("expected").textValue(), data.get("value").textValue());
    }

    private record Change(String expected, String value) {}
}
