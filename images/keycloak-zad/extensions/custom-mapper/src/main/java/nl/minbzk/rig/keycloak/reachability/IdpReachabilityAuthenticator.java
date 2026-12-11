package nl.minbzk.rig.keycloak.reachability;

import nl.minbzk.rig.keycloak.metrics.PrometheusExporter;
import org.keycloak.authentication.AuthenticationFlowContext;
import org.keycloak.authentication.Authenticator;
import org.keycloak.models.IdentityProviderModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.models.UserModel;

/**
 * Stands before the identity-provider-redirector: when the identity provider does not answer,
 * the user gets a page that says so instead of a redirect into a browser error.
 *
 * <p>Passing means {@code attempted()}, so the flow moves on to the redirector. The page has
 * one button, "try anyway", whose POST does the same: the check is Keycloak's view and not
 * the user's, and on 22 October 2026 SSO Rijk still worked from Citrix.
 */
public class IdpReachabilityAuthenticator implements Authenticator {

    static final String FORM = "zad-idp-unreachable.ftl";

    static final String IDENTITY_PROVIDER = "sso-rijk";

    private final IdpReachability reachability;

    IdpReachabilityAuthenticator(IdpReachability reachability) {
        this.reachability = reachability;
    }

    @Override
    public void authenticate(AuthenticationFlowContext context) {
        IdentityProviderModel idp = context.getSession().identityProviders().getByAlias(IDENTITY_PROVIDER);
        if (idp == null || reachability.isReachable(loginUrl(idp))) {
            context.attempted();
            return;
        }

        PrometheusExporter.instance().recordIdpUnreachable(context.getRealm().getName(), idp.getAlias());
        context.challenge(context.form()
                .setAttribute("zadIdpName", displayName(idp))
                .createForm(FORM));
    }

    @Override
    public void action(AuthenticationFlowContext context) {
        context.attempted();
    }

    /** SAML names the login endpoint {@code singleSignOnServiceUrl}, OIDC {@code authorizationUrl}. */
    static String loginUrl(IdentityProviderModel idp) {
        String saml = idp.getConfig().get("singleSignOnServiceUrl");
        return saml != null && !saml.isBlank() ? saml : idp.getConfig().get("authorizationUrl");
    }

    private static String displayName(IdentityProviderModel idp) {
        String displayName = idp.getDisplayName();
        return displayName == null || displayName.isBlank() ? idp.getAlias() : displayName;
    }

    @Override
    public boolean requiresUser() {
        return false;
    }

    @Override
    public boolean configuredFor(KeycloakSession session, RealmModel realm, UserModel user) {
        return true;
    }

    @Override
    public void setRequiredActions(KeycloakSession session, RealmModel realm, UserModel user) {
        // No required actions.
    }

    @Override
    public void close() {
        // Nothing to close.
    }
}
