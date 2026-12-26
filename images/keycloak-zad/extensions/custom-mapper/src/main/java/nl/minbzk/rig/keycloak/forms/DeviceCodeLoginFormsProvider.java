package nl.minbzk.rig.keycloak.forms;

import jakarta.ws.rs.core.Response;
import org.keycloak.forms.login.freemarker.FreeMarkerLoginFormsProvider;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.OAuth2DeviceUserCodeProvider;
import org.keycloak.protocol.oidc.grants.device.DeviceGrantType;

/** Keycloak's own login pages, with the user code of the device flow on the consent page. */
public class DeviceCodeLoginFormsProvider extends FreeMarkerLoginFormsProvider {

    static final String USER_CODE_ATTRIBUTE = "zadDeviceUserCode";

    public DeviceCodeLoginFormsProvider(KeycloakSession session) {
        super(session);
    }

    @Override
    public Response createOAuthGrant() {
        String userCode = authenticationSession.getClientNote(DeviceGrantType.OAUTH2_DEVICE_VERIFIED_USER_CODE);
        if (userCode != null) {
            setAttribute(USER_CODE_ATTRIBUTE, session.getProvider(OAuth2DeviceUserCodeProvider.class).display(userCode));
        }
        return super.createOAuthGrant();
    }
}
