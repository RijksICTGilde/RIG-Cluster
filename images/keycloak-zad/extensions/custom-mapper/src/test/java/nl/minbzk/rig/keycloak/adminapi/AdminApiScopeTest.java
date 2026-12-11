package nl.minbzk.rig.keycloak.adminapi;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyBoolean;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import java.util.Map;
import java.util.stream.Stream;
import org.junit.Before;
import org.junit.Test;
import org.keycloak.models.ClientModel;
import org.keycloak.models.ClientScopeModel;
import org.keycloak.models.RealmModel;

public class AdminApiScopeTest {

    private RealmModel realm;
    private ClientModel client;
    private ClientScopeModel scope;

    @Before
    public void setUp() {
        realm = mock(RealmModel.class);
        client = mock(ClientModel.class);
        scope = mock(ClientScopeModel.class);
        when(scope.getName()).thenReturn(AdminApiScope.SCOPE);
        when(realm.getClientByClientId(AdminApiScope.OPI_CLIENT_ID)).thenReturn(client);
        when(realm.getClientScopesStream()).thenAnswer(invocation -> Stream.of(scope));
        when(client.getClientScopes(true)).thenReturn(Map.of());
    }

    @Test
    public void addsTheScopeAsDefaultWhenItIsMissing() {
        assertTrue(AdminApiScope.ensure(realm, AdminApiScope.OPI_CLIENT_ID));
        verify(client).addClientScope(scope, true);
    }

    @Test
    public void leavesAClientThatAlreadyHasTheScope() {
        when(client.getClientScopes(true)).thenReturn(Map.of(AdminApiScope.SCOPE, scope));
        assertFalse(AdminApiScope.ensure(realm, AdminApiScope.OPI_CLIENT_ID));
        verify(client, never()).addClientScope(any(), anyBoolean());
    }

    @Test
    public void doesNothingOnAKeycloakWithoutTheScope() {
        when(realm.getClientScopesStream()).thenAnswer(invocation -> Stream.empty());
        assertFalse(AdminApiScope.ensure(realm, AdminApiScope.OPI_CLIENT_ID));
        verify(client, never()).addClientScope(any(), anyBoolean());
    }

    @Test
    public void doesNothingWithoutTheClient() {
        when(realm.getClientByClientId(AdminApiScope.OPI_CLIENT_ID)).thenReturn(null);
        assertFalse(AdminApiScope.ensure(realm, AdminApiScope.OPI_CLIENT_ID));
    }
}
