package nl.minbzk.rig.keycloak.reachability;

import java.util.List;
import org.keycloak.Config;
import org.keycloak.authentication.Authenticator;
import org.keycloak.authentication.AuthenticatorFactory;
import org.keycloak.models.AuthenticationExecutionModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.KeycloakSessionFactory;
import org.keycloak.provider.ProviderConfigProperty;

/** Registers {@link IdpReachabilityAuthenticator}. */
public class IdpReachabilityAuthenticatorFactory implements AuthenticatorFactory {

    public static final String PROVIDER_ID = "zad-idp-reachability";

    private static final IdpReachabilityAuthenticator SINGLETON =
            new IdpReachabilityAuthenticator(IdpReachability.shared());

    @Override
    public String getId() {
        return PROVIDER_ID;
    }

    @Override
    public String getDisplayType() {
        return "ZAD Identity provider reachability";
    }

    @Override
    public String getHelpText() {
        return "Shows a clear page when the identity provider does not answer, before the redirect to it.";
    }

    @Override
    public String getReferenceCategory() {
        return "idp-reachability";
    }

    @Override
    public boolean isConfigurable() {
        return false;
    }

    @Override
    public boolean isUserSetupAllowed() {
        return false;
    }

    @Override
    public AuthenticationExecutionModel.Requirement[] getRequirementChoices() {
        return new AuthenticationExecutionModel.Requirement[] {
            AuthenticationExecutionModel.Requirement.ALTERNATIVE,
            AuthenticationExecutionModel.Requirement.DISABLED
        };
    }

    @Override
    public List<ProviderConfigProperty> getConfigProperties() {
        return List.of();
    }

    @Override
    public Authenticator create(KeycloakSession session) {
        return SINGLETON;
    }

    @Override
    public void init(Config.Scope config) {
        // No initialization needed.
    }

    @Override
    public void postInit(KeycloakSessionFactory factory) {
        // No post-initialization needed.
    }

    @Override
    public void close() {
        // Nothing to close.
    }
}
