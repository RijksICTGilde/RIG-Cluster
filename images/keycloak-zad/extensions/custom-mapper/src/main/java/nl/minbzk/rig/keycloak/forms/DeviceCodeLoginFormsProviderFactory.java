package nl.minbzk.rig.keycloak.forms;

import org.keycloak.forms.login.LoginFormsProvider;
import org.keycloak.forms.login.freemarker.FreeMarkerLoginFormsProviderFactory;
import org.keycloak.models.KeycloakSession;

public class DeviceCodeLoginFormsProviderFactory extends FreeMarkerLoginFormsProviderFactory {

    public static final String ID = "zad-device-code";

    @Override
    public LoginFormsProvider create(KeycloakSession session) {
        return new DeviceCodeLoginFormsProvider(session);
    }

    @Override
    public String getId() {
        return ID;
    }

    /** Above 0 makes this the default over Keycloak's own `freemarker`, without a startup flag. */
    @Override
    public int order() {
        return 1;
    }
}
