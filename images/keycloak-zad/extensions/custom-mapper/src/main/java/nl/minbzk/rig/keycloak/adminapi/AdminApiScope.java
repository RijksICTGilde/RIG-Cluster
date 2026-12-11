package nl.minbzk.rig.keycloak.adminapi;

import org.keycloak.models.ClientModel;
import org.keycloak.models.ClientScopeModel;
import org.keycloak.models.RealmModel;

/**
 * Puts the client scope kc-admin-api on the service account of OPI.
 *
 * <p>Since Keycloak 26.8.2 the admin API refuses a token without the audience of that scope,
 * and an upgrade does not add it to an existing client. OPI cannot add it itself: its own token
 * is the one being refused. See features/opi-keycloak-service-account.md.
 */
public final class AdminApiScope {

    static final String SCOPE = "kc-admin-api";
    static final String OPI_CLIENT_ID = "opi-admin-service";

    private AdminApiScope() {
    }

    /** Returns true when the scope was added; a missing client or scope (26.8.1) is a no-op. */
    static boolean ensure(RealmModel realm, String clientId) {
        ClientModel client = realm.getClientByClientId(clientId);
        if (client == null) {
            return false;
        }
        ClientScopeModel scope = realm.getClientScopesStream()
                .filter(candidate -> SCOPE.equals(candidate.getName()))
                .findFirst()
                .orElse(null);
        if (scope == null || client.getClientScopes(true).containsKey(SCOPE)) {
            return false;
        }
        client.addClientScope(scope, true);
        return true;
    }
}
