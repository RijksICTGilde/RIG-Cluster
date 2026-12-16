# Configuration Management

The Operations Manager supports hierarchical configuration loading from multiple sources.

## Configuration Hierarchy

Configuration is loaded in the following order (later sources override earlier ones):

1. **Base `.env` file** - Default development configuration
2. **`.env.{ENVIRONMENT}` files** - One per name in `ENVIRONMENT`, in that order (optional)
3. **ConfigMap mounted `.env` file** - Container/Kubernetes production overrides (optional)

`ENVIRONMENT` is read from the process environment only, never from an `.env` file; OPI logs a warning when a file sets it. It defaults to `production` and takes a comma-separated list: `ENVIRONMENT=local` loads `.env` and `.env.local`, `ENVIRONMENT=production,kubernetes` loads `.env`, `.env.production` and `.env.kubernetes`.

## Environment Files

### 1. Base Configuration (`.env`)
The base `.env` file contains default configuration values for development:

```bash
DEBUG=true
GIT_PROJECTS_SERVER_URL=git://localhost:9090/
# ... other development defaults
```

### 2. Local Development Overrides (`.env.local`)
With `ENVIRONMENT=local`, a `.env.local` file overrides settings for your local development environment:

```bash
# Local development overrides
DEBUG=true
GIT_PROJECTS_SERVER_URL=git://host.docker.internal:9090/
SOPS_AGE_PRIVATE_KEY=AGE-SECRET-KEY-...
```

**Note**: `.env.local` should be added to `.gitignore` to avoid committing local secrets.

### 3. ConfigMap Configuration (Production)
For Kubernetes deployments, use a ConfigMap to provide production configuration:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: operations-manager-config
  namespace: rig-system
data:
  .env: |
    DEBUG=false
    GIT_PROJECTS_SERVER_URL=https://git.example.com/repos/
    OIDC_CLIENT_ID=operations-manager-prod
```

## ConfigMap Mount Paths

The application uses the first of these paths that exists:

1. `/etc/config/.env` (recommended)
2. `/app/config/.env`
3. `/config/.env`
4. Custom path via `CONFIG_ENV_FILE_PATH` environment variable

## Kubernetes Deployment

### Example Deployment with ConfigMap

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: operations-manager
spec:
  template:
    spec:
      containers:
      - name: operations-manager
        image: operations-manager:latest
        env:
        # Optional: Override ConfigMap mount path
        - name: CONFIG_ENV_FILE_PATH
          value: "/etc/config/.env"
        volumeMounts:
        - name: config-volume
          mountPath: /etc/config
          readOnly: true
      volumes:
      - name: config-volume
        configMap:
          name: operations-manager-config
```

### Creating the ConfigMap

```bash
# Create ConfigMap from file
kubectl create configmap operations-manager-config \
  --from-file=.env=config/production.env \
  -n rig-system
```

## Configuration Variables

### Core Settings
- `ENVIRONMENT`: Which `.env.{name}` files to load, comma-separated; process environment only, default `production`
- `DEBUG`: Enable debug logging (true/false)
- `API_TOKEN`: API authentication token

### Git Projects Server Settings
- `GIT_PROJECTS_SERVER_URL`: Git projects server repository URL
- `GIT_PROJECTS_SERVER_USERNAME`: Username for Git projects server authentication
- `GIT_PROJECTS_SERVER_PASSWORD`: Password for Git projects server authentication (can be SOPS encrypted)
- `GIT_PROJECTS_SERVER_BRANCH`: Default branch to use

### Password Settings

`GIT_PROJECTS_SERVER_PASSWORD`, `GIT_ARGO_APPLICATIONS_PASSWORD`, `PROJECT_REPO_PASSWORD`,
`REGISTRY_PASSWORD` and `MAIL_RELAY_ADMIN_PASSWORD` accept the `plain:` prefix on local and the
sandbox only. Elsewhere OPI refuses to start and names the setting: there the secret stands bare in the
SOPS-encrypted env secret (`.env.<cluster>.secrets`).

### OIDC Settings
- `OIDC_CLIENT_ID`: OpenID Connect client ID
- `OIDC_CLIENT_SECRET`: OpenID Connect client secret
- `OIDC_DISCOVERY_URL`: OIDC discovery endpoint URL

### SOPS Settings
- `SOPS_AGE_KEY_FILE`: Path to the mounted platform AGE key (the pod's own source)
- `SOPS_AGE_KEY_CONTENT`: Full SOPS age key content (fallback for local development)
- `SOPS_AGE_PRIVATE_KEY`: SOPS age private key
- `SOPS_AGE_PUBLIC_KEY`: SOPS age public key

Both key types are read: the classic X25519 pair (`age1...` / `AGE-SECRET-KEY-1...`) and the
hybrid post-quantum one (`age1pq1...` / `AGE-SECRET-KEY-PQ-1...`), picked on the prefix. Every
key ZAD generates is post-quantum; see `features/age-post-quantum.md`.
- `PROJECT_KEK_FILE`: Path to the mounted project-KEK, the key the project private keys are
  wrapped with. Only OPI holds it; absent means everything falls back to the platform key
- `PROJECT_KEK_PRIVATE_KEY`, `PROJECT_KEK_PUBLIC_KEY`: parsed out of that file

### ArgoCD Settings
- `ARGOCD_MANAGER`: ArgoCD manager namespace

## Configuration Debugging

The application logs which files it loaded, in order:

```
Configuration loading order: ['.env', '.env.local', '/etc/config/.env']
```

This helps verify which configuration files are being loaded and in what order.

## Best Practices

1. **Keep secrets out of ConfigMaps**: Use Kubernetes Secrets for sensitive data
2. **Use `.env.local` for development**: Never commit local development overrides
3. **Version control ConfigMaps**: Store ConfigMap YAML files in Git
4. **Environment-specific configs**: Use separate ConfigMaps per environment
5. **Validate configuration**: Check logs for configuration loading confirmation

## Example Configuration Flow

```
Development (ENVIRONMENT=local):
.env (base) → .env.local (dev overrides)

Production and staging:
.env (base) → .env.production (if present) → /etc/config/.env (ConfigMap overrides)
```

This ensures consistent base configuration while allowing environment-specific customization.
