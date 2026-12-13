# Static website hosting

The `🌍 میزبانی وب‌سایت` tool accepts HTML or a ZIP with `index.html` and static assets. Users review the upload and tap `انتشار عمومی`. `/host` opens it; `/sites` lists that user's sites. Site files and their Git history are public. Deletion removes the current published files; it does not erase Git history. Never upload passwords or private files.

There is **no automatic site expiry**. The bot's temporary input files are removed after processing; the published sites and ownership records persist independently. GitHub's own service limits still apply.

Configure these values privately in `.env`:

```dotenv
GITHUB_TOKEN=
GITHUB_USERNAME=
GITHUB_PAGES_REPO=
```

Use Mahdi's actual GitHub username, a dedicated public repository and a token belonging to that account. A fine-grained token needs **Contents: read/write**, **Pages: read/write**, and repository metadata access. Create the public repository first and grant the token access to it. The service can create a repository with an appropriately scoped classic token; a repository-scoped fine-grained token generally cannot create one. Do not paste tokens into Telegram or commit `.env`.

The service uses the GitHub REST API, a `chanteh-pages` branch and branch-based GitHub Pages at `/`. An existing Pages site on another branch is left untouched and causes a configuration notice; choose another repository. Root `.nojekyll` disables Jekyll processing. Each site has an opaque folder under `sites/`. Shared repository commits use non-forced updates with conflict retries; other users' folders and unrelated files are preserved.

The bot returns `https://<username>.github.io/<repository>/sites/<id>/` only after the index and a unique deployment marker return HTTP 200. A queued build displays `در حال انتشار` and a status button, without claiming a live URL. Refreshing status does not expire or delete a site. Missing credentials display a clear notice without contacting GitHub.

Deployment is asynchronous. After configuring `.env`, rebuild/recreate the bot with Docker Compose to reload settings. The database schema adds `hosted_sites` on normal startup; tests use temporary SQLite databases.

Accepted bundles have up to 150 files, 10 MB per file and 40 MB expanded total (Telegram input download remains 20 MB). These are resource limits, not hosting lifetimes. ZIP traversal, links, hidden/configuration files and server-side code are rejected. Use relative asset links for project-folder hosting; absolute `/assets/...` references point at the account's domain root.
