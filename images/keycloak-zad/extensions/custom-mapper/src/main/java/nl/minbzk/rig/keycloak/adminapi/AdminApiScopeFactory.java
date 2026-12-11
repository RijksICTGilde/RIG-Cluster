package nl.minbzk.rig.keycloak.adminapi;

import org.jboss.logging.Logger;
import org.keycloak.Config;
import org.keycloak.events.Event;
import org.keycloak.events.EventListenerProvider;
import org.keycloak.events.EventListenerProviderFactory;
import org.keycloak.events.admin.AdminEvent;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.KeycloakSessionFactory;
import org.keycloak.models.RealmModel;
import org.keycloak.models.utils.KeycloakModelUtils;
import org.keycloak.models.utils.PostMigrationEvent;

/**
 * Runs {@link AdminApiScope} on every start, after the database migration. It is an event
 * listener only to get that startup hook: the listener itself does nothing and is never enabled.
 */
public class AdminApiScopeFactory implements EventListenerProviderFactory {

    static final String ID = "zad-admin-api-scope";

    private static final Logger logger = Logger.getLogger(AdminApiScopeFactory.class);

    private static final EventListenerProvider NO_OP = new EventListenerProvider() {
        @Override
        public void onEvent(Event event) {
        }

        @Override
        public void onEvent(AdminEvent event, boolean includeRepresentation) {
        }

        @Override
        public void close() {
        }
    };

    @Override
    public EventListenerProvider create(KeycloakSession session) {
        return NO_OP;
    }

    @Override
    public void init(Config.Scope config) {
    }

    @Override
    public void postInit(KeycloakSessionFactory factory) {
        factory.register(event -> {
            if (event instanceof PostMigrationEvent) {
                KeycloakModelUtils.runJobInTransaction(factory, session -> {
                    RealmModel master = session.realms().getRealmByName(Config.getAdminRealm());
                    if (master != null && AdminApiScope.ensure(master, AdminApiScope.OPI_CLIENT_ID)) {
                        logger.infof("Gave client '%s' the default client scope '%s'",
                                AdminApiScope.OPI_CLIENT_ID, AdminApiScope.SCOPE);
                    }
                });
            }
        });
    }

    @Override
    public void close() {
    }

    @Override
    public String getId() {
        return ID;
    }
}
