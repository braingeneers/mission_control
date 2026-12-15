package org.braingeneers.keycloak.mailbox;

import com.fasterxml.jackson.core.JsonParser;
import com.fasterxml.jackson.databind.DeserializationFeature;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectReader;
import jakarta.ws.rs.core.MediaType;
import jakarta.ws.rs.core.Response;
import org.keycloak.models.ClientModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.models.UserModel;
import org.keycloak.representations.AccessToken;
import org.keycloak.services.Urls;
import org.keycloak.services.resources.admin.AdminAuth;
import org.keycloak.util.JsonSerialization;

import java.io.IOException;
import java.io.InputStream;
import java.util.Map;
import java.util.regex.Pattern;

final class AccountsAdminRequests {
    private static final String WEB_REALM = "braingeneers-web";
    private static final String ACCOUNTS_CLIENT = "accounts-console";
    private static final int MAX_BODY = 1024;
    private static final Pattern CANONICAL_UUID = Pattern.compile("[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}");
    private static final ObjectReader READER = JsonSerialization.mapper.reader()
            .with(JsonParser.Feature.STRICT_DUPLICATE_DETECTION)
            .with(DeserializationFeature.FAIL_ON_TRAILING_TOKENS);

    private AccountsAdminRequests() {}

    static boolean isAccountsService(KeycloakSession session, RealmModel realm, AdminAuth auth) {
        return isWebRealmService(session, realm, auth) && ACCOUNTS_CLIENT.equals(auth.getClient().getClientId());
    }

    static boolean isWebRealmService(KeycloakSession session, RealmModel realm, AdminAuth auth) {
        if (auth == null || !WEB_REALM.equals(realm.getName()) || !realm.isEnabled()
                || !realm.getId().equals(auth.getRealm().getId())) {
            return false;
        }
        ClientModel client = auth.getClient();
        UserModel actor = auth.getUser();
        AccessToken token = auth.getToken();
        if (client == null || actor == null || token == null || !actor.isEnabled() || !client.isEnabled()
                || client.isPublicClient() || !client.isServiceAccountsEnabled()
                || !realm.getId().equals(client.getRealm().getId())
                || !client.getClientId().equals(token.getIssuedFor())
                || !actor.getId().equals(token.getSubject()) || !client.getId().equals(actor.getServiceAccountClientLink())
                || !Urls.realmIssuer(session.getContext().getUri().getBaseUri(), WEB_REALM).equals(token.getIssuer())) {
            return false;
        }
        UserModel service = session.users().getServiceAccount(client);
        return service != null && service.getId().equals(actor.getId());
    }

    static JsonNode readRequest(InputStream body, String... fields) throws IOException {
        if (body == null) {
            throw new IOException("Request body required");
        }
        byte[] bytes = body.readNBytes(MAX_BODY + 1);
        if (bytes.length == 0 || bytes.length > MAX_BODY) {
            throw new IOException("Invalid request size");
        }
        JsonNode document = READER.readTree(bytes);
        if (document == null || !document.isObject() || document.size() != fields.length) {
            throw new IOException("Invalid request fields");
        }
        for (String field : fields) {
            if (!document.path(field).isTextual()) {
                throw new IOException("Invalid request field type");
            }
        }
        return document;
    }

    static Account readAccount(JsonNode document) throws IOException {
        String subject = document.path("subject").textValue();
        String email = document.path("email").textValue();
        if (!CANONICAL_UUID.matcher(subject).matches() || email.isBlank() || email.length() > 320
                || email.codePoints().anyMatch(Character::isISOControl)) {
            throw new IOException("Invalid account reference");
        }
        return new Account(subject, email);
    }

    static Response reject(Response.Status status, String code) {
        return Response.status(status).type(MediaType.APPLICATION_JSON_TYPE).entity(Map.of("error", code)).build();
    }

    record Account(String subject, String email) {}
}
