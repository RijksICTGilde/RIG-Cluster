package nl.minbzk.rig.keycloak.forms;

import static org.junit.Assert.assertEquals;

import java.util.Map;
import org.junit.Test;
import org.keycloak.forms.login.LoginFormsSpi;
import org.keycloak.forms.login.freemarker.FreeMarkerLoginFormsProviderFactory;
import org.keycloak.provider.ProviderFactory;
import org.keycloak.services.DefaultKeycloakSessionFactory;

public class DeviceCodeLoginFormsProviderFactoryTest {

    @Test
    public void keycloakPicksThisProviderOverItsOwn() {
        ProviderFactory<?> own = new FreeMarkerLoginFormsProviderFactory();
        ProviderFactory<?> ours = new DeviceCodeLoginFormsProviderFactory();

        String chosen = DefaultKeycloakSessionFactory.resolveDefaultProvider(
                Map.of(own.getId(), own, ours.getId(), ours), new LoginFormsSpi());

        assertEquals(DeviceCodeLoginFormsProviderFactory.ID, chosen);
    }
}
