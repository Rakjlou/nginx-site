# nginx-site

A Bash script to manage nginx-based websites with dedicated system users, automatic SSL certificates, and optional systemd services for applications.

## Features

- **Simple Setup**: Create static or application sites with a single command
- **Git-Based Deployments**: All projects are deployed from Git repositories
- **Automatic SSL**: Integrated certbot for automatic HTTPS setup
- **Systemd Integration**: Application sites get automatic systemd service management
- **Application Lifecycle**: Optional project manifests provide install, update, check, status, and multi-service management
- **Isolated Users**: Each project runs under its own system user
- **Clean Structure**: Organized directory layout for configs, logs, and site files

## Prerequisites

Before using nginx-site, ensure these tools are installed on your system:

- `nginx` - Web server
- `git` - Version control for deployments
- `certbot` - SSL certificate management
- `jq` - JSON manifest parsing (required only for managed applications)

**Installation example (Debian/Ubuntu):**
```bash
sudo apt update
sudo apt install nginx git certbot python3-certbot-nginx jq
```

## Installation

1. Clone or download the `nginx-site` script:
   ```bash
   git clone https://github.com/yourusername/nginx-site.git
   cd nginx-site
   ```

2. Make it executable and move to your PATH:
   ```bash
   chmod +x nginx-site
   sudo mv nginx-site /usr/local/bin/
   ```

3. **Configure your main domain** (REQUIRED):
   ```bash
   sudo nginx-site setup yourdomain.com
   ```

   This creates `/etc/nginx-site.conf` with your domain configuration. All sites will be created as subdomains of this domain.

### About Subdomains

**All sites are automatically created as subdomains of your main domain.**

The subdomain is derived from your Git repository name:
- Repository: `github.com/user/myblog` → Creates `myblog.example.com`
- Repository: `github.com/user/api` → Creates `api.example.com`
- Repository: `github.com/user/my-awesome-app` → Creates `my-awesome-app.example.com`

This approach:
- **Automatic**: No need to specify subdomains manually
- **Consistent**: Repository name = subdomain name = project name
- **Organized**: All sites under one domain
- **Simple SSL**: Automatic certificate management per subdomain

**To reconfigure your domain:**
```bash
sudo nginx-site setup newdomain.com
```

**Configuration file location:** `/etc/nginx-site.conf`

## Architecture

Each project follows this structure:

```
/home/{project}/
├── config/
│   ├── nginx.conf          # Nginx configuration (symlinked to sites-enabled)
│   └── .env                # Environment variables (apps only)
├── site/                   # Git repository cloned here
└── logs/                   # Nginx access and error logs
```

**Principles:**
- One project = one system user = one home directory
- Git-based deployments only
- Simple, opinionable templates

## Usage

### Dry Run Mode

All commands that modify the system support a `--dry-run` flag to preview changes without executing them:

```bash
# Preview what would happen when creating a site
# Subdomain is derived from repo name: blog.yourdomain.com
sudo nginx-site create static --repo https://github.com/user/blog.git --dry-run

# Preview service start
sudo nginx-site start myproject --dry-run

# Preview removal
sudo nginx-site remove myproject --dry-run
```

In dry-run mode:
- Commands are echoed with `[DRY-RUN]` prefix instead of being executed
- File contents (nginx configs, systemd services, .env files) are displayed
- No actual changes are made to the system
- Interactive confirmations are skipped

This is useful for:
- Verifying what will be created before committing
- Understanding what files and commands are involved
- Testing configurations
- Documentation and learning

### Create a Static Site

```bash
# Creates myblog.yourdomain.com (subdomain derived from repo name 'myblog')
nginx-site create static --repo https://github.com/user/myblog.git
```

This creates:
- System user based on repository name (`myblog`)
- Subdomain automatically: `myblog.yourdomain.com`
- Directory structure at `/home/myblog/`
- Nginx configuration serving static files
- SSL certificate via certbot for the subdomain

**After creation:**
1. Ensure your static files are in `/home/myblog/site`
2. Run `nginx-site start myblog`

### Create an Application Site

```bash
# Creates myapi.yourdomain.com (subdomain derived from repo name 'myapi')
nginx-site create app \
  --repo https://github.com/user/myapi.git \
  --start "npm start" \
  --port 3000
```

**Optional:** Omit `--port` to auto-detect the first available port in range 3000-4000. Ports assigned to stopped projects stay reserved, and `create` refuses a port already used or assigned.

This creates everything from static sites, plus:
- Systemd service file
- Nginx reverse proxy configuration
- `.env` file for environment variables

**After creation:**
1. Install application dependencies: `cd /home/{project}/site && npm install`
2. Edit environment variables: `/home/{project}/config/.env`
3. Run `nginx-site start {project}`

### Manage Projects

```bash
# Start a project (enables and starts services, reloads nginx)
nginx-site start {project}

# Stop a project (stops the application service)
nginx-site stop {project}

# Restart a project (restarts the application service)
nginx-site restart {project}

# Check project status
nginx-site status {project}

# List all managed projects
nginx-site list

# Show configuration file paths
nginx-site config {project}

# Apply the current ownership rules to a project created before 1.2
nginx-site secure {project} --dry-run
nginx-site secure {project}

# Remove a project completely
nginx-site remove {project}
```

## Examples

### Static HTML Site

```bash
# Create a simple static site at myblog.yourdomain.com
# (subdomain automatically derived from repo name 'myblog')
sudo nginx-site create static --repo https://github.com/user/myblog.git

# Start the site
sudo nginx-site start myblog
```

### Node.js Application

```bash
# Create a Node.js API at myapi.yourdomain.com
# (subdomain automatically derived from repo name 'myapi')
sudo nginx-site create app --repo https://github.com/user/myapi.git --start "node index.js"

# Install dependencies
cd /home/myapi/site
sudo -u myapi npm install

# Configure environment
sudo nano /home/myapi/config/.env

# Start the service
sudo nginx-site start myapi
```

### Python Flask Application

```bash
# Create a Flask app at myflaskapp.yourdomain.com
# (subdomain automatically derived from repo name 'myflaskapp')
sudo nginx-site create app \
  --repo https://github.com/user/myflaskapp.git \
  --start "/home/myflaskapp/site/venv/bin/python app.py" \
  --port 5000

# Setup Python environment (as the project user)
cd /home/myflaskapp/site
sudo -u myflaskapp python3 -m venv venv
sudo -u myflaskapp venv/bin/pip install -r requirements.txt

# Start the service
sudo nginx-site start myflaskapp
```

## Configuration Files

### Nginx Configurations

Nginx configurations are stored in `/home/{project}/config/nginx.conf` and symlinked to `/etc/nginx/sites-enabled/{project}`.

**Static Site Template:**
- Serves files from `/home/{project}/site`
- Default index: `index.html`
- Supports clean URLs (`/about` serves `about.html`)
- Hidden files (`.git`, `.env`...) return 404, except `/.well-known/`

**Application Site Template:**
- Reverse proxy to `http://127.0.0.1:{port}`
- Proper proxy headers for IP forwarding
- 100MB max upload size
- 300s timeout for long requests

After certbot runs, SSL configuration is automatically added.

### Systemd Services

Application sites get a systemd service at `/etc/systemd/system/{project}.service`:

```ini
[Unit]
Description={project} application service
After=network.target

[Service]
ExecStart={your-command}
WorkingDirectory=/home/{project}/site
EnvironmentFile=/home/{project}/config/.env
User={project}
Group={project}
Restart=always
RestartSec=10
NoNewPrivileges=true
PrivateTmp=true
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

### Environment Variables

Applications can use environment variables via `/home/{project}/config/.env`:

```bash
# Example .env file
PORT=3000
NODE_ENV=production
DATABASE_URL=postgresql://localhost/mydb
API_KEY=your-secret-key
```

## Deployment Workflow

### Managed applications (nginx-site 1.1)

A repository can opt in by committing `nginx-site.json`:

```json
{
  "version": 1,
  "script": "deploy/manage.sh",
  "hooks": {
    "install": "root",
    "update": "root",
    "check": "project",
    "status": "project"
  },
  "units": ["myapp.service", "myapp-worker.service", "myapp-cleanup.timer"]
}
```

The script is a Bash entry point invoked with one argument: `install`, `update`, `check`, or `status`. Install/update/check are required; the additional status hook is optional. Each hook explicitly chooses the root or project execution account. The manifest is parsed as data with jq and is never sourced. Hook paths must stay inside the repository, including after symlink resolution.

```bash
sudo nginx-site install myapp --dry-run
sudo nginx-site install myapp
sudo nginx-site start myapp
sudo nginx-site check myapp
sudo nginx-site status myapp
sudo nginx-site logs myapp --follow
sudo nginx-site update myapp
sudo nginx-site stop myapp
```

- **nginx-site** owns the Unix user, Git checkout, Nginx/HTTPS, lifecycle locking and calls to systemd. Start/stop/restart/status cover all declared units. Logs include those units and the matching service for a declared timer.
- **The project hook** owns dependencies, application configuration, unit files and readiness checks. Installation/update must be idempotent and preserve data and secrets. Hooks install files but leave service start/stop and `systemctl daemon-reload` to nginx-site.
- **systemd** owns process supervision and dependencies. Declare only units owned by this application; shared infrastructure such as nginx or tailscaled should be dependencies, not managed application units.

Hooks run in the checkout directory with `NGINX_SITE_PROJECT`, `NGINX_SITE_HOME` and `NGINX_SITE_ROOT` set. New application sites also get public metadata at `/home/<project>/config/nginx-site.json` containing `project`, `domain` and `port`. The environment file is not sourced by nginx-site or injected into hooks; recipes can handle secrets in their native format. Root hooks execute trusted repository code: review them before installation/update.

`install` requires all application units to be stopped, runs its recipe and reloads systemd. An application volume that is still mounted also counts as running. `start` validates Nginx, enables/starts the declared units, runs the application check, then reloads Nginx. A failed start/check stops the application's units.

`update` refuses local changes and non-fast-forward Git histories. It fetches before stopping anything, stops the old units, fast-forwards the checkout, loads the new manifest and runs the update recipe. It disables removed units and restarts/checks the new ones only if the application was previously running. A stopped application stays stopped. Failure after shutdown leaves it stopped and returns an error. The checkout or dependencies may already have changed: this version provides **no transactional or database rollback**. Repair the cause and rerun; it never resets or discards local work automatically.

Mutating commands are serialized per project with `flock` (util-linux). `--dry-run` prints operations without executing hooks, fetching Git or changing services. It describes the current manifest, not an upstream revision that has not been fetched.

For private Git repositories, `create` can configure access after creating the Unix user and before cloning:

```bash
sudo nginx-site create app \
  --repo git@github.com:owner/myapp.git \
  --identity /root/.ssh/myapp-deploy-key \
  --known-hosts /root/.ssh/known_hosts \
  --start "/usr/bin/node /home/myapp/site/server.js" \
  --port 3000
```

Use a dedicated read-only deploy key authorized on the repository and an already-verified known-hosts file. The tool copies them into the new account's `.ssh` directory, selects the key explicitly and requires strict host checking. Credentials never enter the Git URL. The same key remains available for updates.

New application Nginx configurations include `/home/<project>/config/nginx.d/*.conf` inside their server block. Recipes can install snippets there. Nginx forwards the direct client's IP; with a load balancer/CDN, configure trusted real-IP handling first. Existing configurations are not rewritten by an upgrade: add the include and public metadata explicitly when adopting a manifest for an older site.

Sites without a manifest retain their existing behavior and do not need jq. `remove` remains available for legacy sites. Removal of managed applications is refused until an application-specific uninstall contract exists, because their homes may contain mounted remote storage.

### Legacy repositories without a manifest

1. **Initial Setup:**
   ```bash
   sudo nginx-site create app --repo {url} --start "{command}"
   # Subdomain is automatically derived from repository name
   ```

2. **Install Dependencies:**
   ```bash
   cd /home/{project}/site
   sudo -u {project} npm install  # or pip install, etc.
   ```

3. **Configure Environment:**
   ```bash
   sudo nano /home/{project}/config/.env
   ```

4. **Start Services:**
   ```bash
   sudo nginx-site start {project}
   ```

5. **Updates (redeploy):**
   ```bash
   cd /home/{project}/site
   sudo -u {project} git pull
   sudo -u {project} npm install  # if dependencies changed
   sudo nginx-site restart {project}
   ```

## Logs

View logs using standard Linux tools:

```bash
# Nginx access logs
tail -f /home/{project}/logs/access.log

# Nginx error logs
tail -f /home/{project}/logs/error.log

# Application logs (systemd journal)
sudo journalctl -u {project}.service -f
```

## Limitations & Design Decisions

### What nginx-site Handles:
- Infrastructure setup (users, directories, configs)
- Service management (systemd, nginx)
- SSL certificates (via certbot)

### What nginx-site Does NOT Handle:
- Application dependencies and builds directly (managed applications delegate them to project hooks)
- Dependency validation (checking if nginx/git/certbot are installed)
- Database setup
- Backup/restore functionality

### User Responsibilities:
- Installing system dependencies (nginx, git, certbot)
- Running application-specific setup after creation
- Ensuring unique ports, domains, and project names
- Managing application builds and dependencies
- Database and external service configuration

## Troubleshooting

### Service won't start

```bash
# Check service status
sudo systemctl status {project}.service

# View detailed logs
sudo journalctl -u {project}.service -n 50

# Check if port is available
sudo ss -tlnp | grep :{port}
```

### Nginx configuration errors

```bash
# Test nginx config
sudo nginx -t

# View nginx error log
sudo tail -f /var/log/nginx/error.log

# Check project-specific error log
sudo tail -f /home/{project}/logs/error.log
```

### SSL certificate issues

```bash
# Manually run certbot
sudo certbot --nginx -d {domain}

# Check certificate status
sudo certbot certificates

# Renew certificates
sudo certbot renew
```

### Permission issues

```bash
# Restore the expected ownership (never chown the whole home to the project:
# it would let the application rewrite files that root trusts)
sudo nginx-site secure {project}

# Check file permissions
ls -la /home/{project}
```

## Security Considerations

- Each project runs under its own system user, and application processes run as non-root users
- Commands only act on projects created by nginx-site, never on other accounts
- `create` refuses a name already used by a system unit, an nginx site or a home directory
- A manifest can only declare units of its own project: system units and units of other projects are refused

Root reads or writes some files in a project's home, so the project must not be able to replace them:

| Path | Owner | Mode | Project access |
| --- | --- | --- | --- |
| `/home/{project}` | `root:{project}` | 1771 | create and manage its own files |
| `config/` | `root:{project}` | 1770 | create and manage its own files |
| `config/nginx.conf`, `config/nginx.d/` | `root:root` | 644, 755 | read |
| `config/.env`, `config/nginx-site.json` | `root:{project}` | 640 | read |
| `logs/` | `root:www-data` | 750 | none |
| `site/` | `{project}:www-data` | 750 | full |

Other projects cannot read any of these directories.

**Upgrading from an older version:** existing projects keep their old permissions until you run `sudo nginx-site secure {project}`. It can be run again safely, and reloads nginx. It refuses to run if the application writes its own files in `logs/`. An application or a `project` hook that modifies `config/.env` itself will no longer be able to. The project could edit `nginx.conf` and `nginx.d/` until then, so review them afterwards. The systemd hardening (`NoNewPrivileges`, `PrivateTmp`) only applies to services created from 1.2 on.

**Known limitation:** the manifest and `root` hooks run from `site/`, which the project owns. A compromised application can alter them and obtain root at the next `install` or `update`. Until this is redesigned, use `root` hooks only for applications you trust with root.

**Project registry:** `/var/lib/nginx-site/projects/{project}` identifies a managed project. This root-owned text file lists the systemd units it owns, one per line, and is empty for static sites and for projects whose units have not been recorded yet.

## Contributing

Run `bash -n nginx-site` and `bash test/lifecycle.sh` on Linux with jq, Git and util-linux installed. The tests use temporary repositories and fake system commands; they do not provision sites or change real services.

`test/security.sh` checks real accounts, permissions and nginx. It creates and deletes accounts, so run it as root **in a disposable container only**: `NGINX_SITE_DISPOSABLE=yes bash test/security.sh`.

This is a simple, opinionated tool. When contributing:

- Follow KISS and DRY principles
- Keep orchestration in Bash; use jq for declarative manifests rather than maintaining a custom parser
- Keep the code self-documenting
- Don't over-engineer solutions

## License

MIT License - Use freely, modify as needed.

## Future Enhancements (Out of Scope)

These features are intentionally not included to keep the tool simple:

- Database setup and management
- Backup/restore functionality
- Migration from existing configurations
- SSL certificate revocation on remove
- Multiple domains per project
- Complex nginx configuration beyond project includes
- Direct application dependency/build management (delegated to project hooks)
