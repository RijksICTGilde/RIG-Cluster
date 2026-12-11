package nl.minbzk.rig.keycloak.reachability;

import static org.junit.Assert.assertEquals;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.RETURNS_SELF;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import jakarta.ws.rs.core.Response;
import java.util.HashMap;
import java.util.Map;
import org.junit.Before;
import org.junit.Test;
import org.keycloak.authentication.AuthenticationFlowContext;
import org.keycloak.forms.login.LoginFormsProvider;
import org.keycloak.models.IdentityProviderModel;
import org.keycloak.models.IdentityProviderStorageProvider;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;

public class IdpReachabilityAuthenticatorTest {

    private static final String SSO = "https://engine.example.invalid/authentication/idp/single-sign-on";

    private AuthenticationFlowContext context;
    private IdentityProviderStorageProvider identityProviders;
    private LoginFormsProvider form;
    private IdentityProviderModel idp;

    @Before
    public void setUp() {
        context = mock(AuthenticationFlowContext.class);
        KeycloakSession session = mock(KeycloakSession.class);
        identityProviders = mock(IdentityProviderStorageProvider.class);
        RealmModel realm = mock(RealmModel.class);
        form = mock(LoginFormsProvider.class, RETURNS_SELF);
        when(context.getSession()).thenReturn(session);
        when(context.getRealm()).thenReturn(realm);
        when(context.form()).thenReturn(form);
        when(form.createForm(anyString())).thenReturn(mock(Response.class));
        when(session.identityProviders()).thenReturn(identityProviders);
        when(realm.getName()).thenReturn("rig-platform");

        idp = new IdentityProviderModel();
        idp.setAlias(IdpReachabilityAuthenticator.IDENTITY_PROVIDER);
        idp.setDisplayName("SSO Rijk");
        Map<String, String> config = new HashMap<>();
        config.put("singleSignOnServiceUrl", SSO);
        idp.setConfig(config);
        when(identityProviders.getByAlias(IdpReachabilityAuthenticator.IDENTITY_PROVIDER)).thenReturn(idp);
    }

    private static IdpReachability answering(boolean answers) {
        return new IdpReachability(System::currentTimeMillis, uri -> answers);
    }

    @Test
    public void aReachableProviderPassesOnToTheRedirector() {
        new IdpReachabilityAuthenticator(answering(true)).authenticate(context);

        verify(context).attempted();
        verify(context, never()).challenge(any());
    }

    @Test
    public void anUnreachableProviderGetsThePageWithItsName() {
        new IdpReachabilityAuthenticator(answering(false)).authenticate(context);

        verify(form).setAttribute("zadIdpName", "SSO Rijk");
        verify(form).createForm(IdpReachabilityAuthenticator.FORM);
        verify(context).challenge(any());
        verify(context, never()).attempted();
    }

    @Test
    public void aRealmWithoutTheProviderIsLeftAlone() {
        when(identityProviders.getByAlias(IdpReachabilityAuthenticator.IDENTITY_PROVIDER)).thenReturn(null);

        new IdpReachabilityAuthenticator(answering(false)).authenticate(context);

        verify(context).attempted();
    }

    @Test
    public void tryingAnywayPassesOnToTheRedirector() {
        new IdpReachabilityAuthenticator(answering(false)).action(context);

        verify(context).attempted();
        verify(context, never()).challenge(any());
    }

    @Test
    public void anOidcProviderIsCheckedOnItsAuthorizationUrl() {
        Map<String, String> config = new HashMap<>();
        config.put("authorizationUrl", "https://keycloak.example.invalid/realms/rig-platform/protocol/openid-connect/auth");
        idp.setConfig(config);

        assertEquals(config.get("authorizationUrl"), IdpReachabilityAuthenticator.loginUrl(idp));
    }
}
