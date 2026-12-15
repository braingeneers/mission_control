package org.braingeneers.keycloak.mailbox;

import jakarta.ws.rs.core.Response;
import org.keycloak.Config;
import org.keycloak.authentication.AuthenticationFlowContext;
import org.keycloak.authentication.AuthenticationFlowError;
import org.keycloak.authentication.Authenticator;
import org.keycloak.authentication.AuthenticatorFactory;
import org.keycloak.authentication.authenticators.broker.AbstractIdpAuthenticator;
import org.keycloak.authentication.authenticators.broker.util.SerializedBrokeredIdentityContext;
import org.keycloak.broker.provider.BrokeredIdentityContext;
import org.keycloak.events.Errors;
import org.keycloak.models.AuthenticationExecutionModel;
import org.keycloak.models.FederatedIdentityModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.KeycloakSessionFactory;
import org.keycloak.models.UserModel;
import org.keycloak.models.UserSessionModel;
import org.keycloak.provider.ProviderConfigProperty;
import org.keycloak.services.managers.AuthenticationManager;

import java.util.List;

public final class InvitationSessionGuardFactory implements AuthenticatorFactory {
    static final String ID = "braingeneers-invite-session-guard";
    private static final Authenticator GUARD = new Guard();

    @Override
    public Authenticator create(KeycloakSession session) {
        return GUARD;
    }

    @Override
    public String getId() {
        return ID;
    }

    @Override
    public String getDisplayType() {
        return "Check the Accounts invitation session";
    }

    @Override
    public String getHelpText() {
        return "Check for a different Keycloak user session before creating a CILogon invitation profile.";
    }

    @Override
    public String getReferenceCategory() {
        return ID;
    }

    @Override
    public boolean isConfigurable() {
        return false;
    }

    @Override
    public AuthenticationExecutionModel.Requirement[] getRequirementChoices() {
        return new AuthenticationExecutionModel.Requirement[] {
                AuthenticationExecutionModel.Requirement.REQUIRED, AuthenticationExecutionModel.Requirement.DISABLED
        };
    }

    @Override
    public boolean isUserSetupAllowed() {
        return false;
    }

    @Override
    public List<ProviderConfigProperty> getConfigProperties() {
        return List.of();
    }

    @Override
    public void init(Config.Scope config) {}

    @Override
    public void postInit(KeycloakSessionFactory factory) {}

    @Override
    public void close() {}

    private static final class Guard extends AbstractIdpAuthenticator {
        private static final String INVITATION_CALLBACK =
                "https://accounts.braingeneers.gi.ucsc.edu/invite/callback";

        @Override
        protected void authenticateImpl(AuthenticationFlowContext context, SerializedBrokeredIdentityContext serialized,
                                        BrokeredIdentityContext broker) {
            var authentication = context.getAuthenticationSession();
            if ("braingeneers-web".equals(context.getRealm().getName())
                    && "mission-control-web".equals(authentication.getClient().getClientId())
                    && INVITATION_CALLBACK.equals(authentication.getRedirectUri())
                    && "cilogon".equals(broker.getIdpConfig().getAlias())) {
                UserModel attached = attachedUser(context);
                if (attached != null) {
                    var incoming = new FederatedIdentityModel("cilogon", broker.getId(), null, null);
                    UserModel linked = context.getSession().users().getUserByFederatedIdentity(context.getRealm(), incoming);
                    if (linked == null || !attached.getId().equals(linked.getId())) {
                        sendFailureChallenge(context, Response.Status.CONFLICT, Errors.DIFFERENT_USER_AUTHENTICATED,
                                "braingeneersInvitationBrowserConflict", AuthenticationFlowError.IDENTITY_PROVIDER_ERROR);
                        return;
                    }
                }
            }
            context.success();
        }

        private UserModel attachedUser(AuthenticationFlowContext context) {
            KeycloakSession session = context.getSession();
            var realm = context.getRealm();
            UserSessionModel attached = session.sessions().getUserSession(realm,
                    context.getAuthenticationSession().getParentSession().getId());
            if (attached != null && AuthenticationManager.isSessionValid(realm, attached)) {
                return attached.getUser();
            }
            var cookie = AuthenticationManager.authenticateIdentityCookie(session, realm, true);
            return cookie == null ? null : cookie.user();
        }

        @Override
        protected void actionImpl(AuthenticationFlowContext context, SerializedBrokeredIdentityContext serialized,
                                  BrokeredIdentityContext broker) {
            authenticateImpl(context, serialized, broker);
        }

        @Override
        public boolean requiresUser() {
            return false;
        }

        @Override
        public boolean configuredFor(KeycloakSession session, org.keycloak.models.RealmModel realm, UserModel user) {
            return true;
        }
    }
}
