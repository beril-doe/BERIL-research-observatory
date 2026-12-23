# OpenViking Deployment on SPIN notes
## Short-short version for dev re-deployment
1. Build Dockerfile with command (from repo root):  
```
docker build \  
-t registry.nersc.gov/kbase/beril-openviking:develop \  
--platform linux/amd64 \  
--push \  
knowledge/openviking/
```
2. Make sure secrets are set / updated.
3. Redeploy the knowledge-engine/beril-open-viking container.
4. **On first deploy only** create admin account and user account using the OV server secret (see below)

## Longer version for dev deployment choices and such
### Dockerfile
The Dockerfile's pretty simple. It installs a pinned version of OpenViking and the Google-centric LiteLLM adapter (not installed with OpenViking, but needed for Google Cloud Provider (GCP) models), plus `libcairo2`, which OpenViking needs to parse SVG files.

LiteLLM is pinned **newer than OpenViking's own pin**: OpenViking 0.5.10 requires exactly `litellm==1.103.10`, and the image installs `litellm==1.114.1` over it, so `pip check` reports a conflict. That is deliberate. The root `pyproject.toml` overrides the same version under `[tool.uv]`; change the two together. After any change to either version, run the embedding + VLM smoke test (`knowledge/scripts/smoke_ingest_openviking.py`) against the new image before deploying. If it fails, go back to OpenViking's own pin.

The image also **uninstalls `orjson`**, which OpenViking 0.5.10 requires. `orjson` up to 3.13.0, the latest release, has an unpatched critical CVE (CVE-2026-120506), and a vulnerability scan flags it. In OpenViking, only the embedded gateway uses `orjson`. The gateway is off by default, and our `ov.conf` has no `gateway` section. Nothing else in the image imports it: the server, the ingest pipeline and the LiteLLM model backends all load without it. So `pip check` reports a second deliberate conflict. Two consequences:
* If the gateway is ever enabled (`gateway.enabled`), the server will fail at startup with an `ImportError`. Reinstall `orjson` first.
* Once a fixed `orjson` (newer than 3.13.0) is released, drop the `pip uninstall` line and install the fixed version.

It creates an `openviking` group and `ov` user and sets them to the right SPIN user id for deployment there.

Finally, it makes a `/ov` directory where all the OpenViking stuff should get stored.

### Deployment stack
Deployment is done on NERSC SPIN, which uses Rancher2 / Kubernetes for managing deployments. The stack uses the following:

*Secrets*
* openviking-secrets - holds the OV_ROOT_API_KEY key that has the root key for running the server remotely
* openviking-gcp-key - holds the JSON of the GCP key (created with the KBase account). This gets mounted to disk

*ConfigMaps*  
* openviking-config - non-secret config variables required for GCP, and the full JSON of the OpenViking config. These all get mounted to disk for simplicity, only `ov.conf` is used

*Workloads/Deployments*  
* imports OV_ROOT_API_KEY, VERTEXAI_LOCATION, VERTEXAI_PROJECT as environment variables
* mounts gcp key to /var/secrets/gcp/gcp-key.json (as Secret)
* mounts ov config to /var/openviking/ov.conf (as ConfigMap)
* mounts PersistentVolumeClaim to /ov/workspace - this is where the data lives

*Ingress*
* We want to keep it on the same "host" as https://beril.kbase.us (and https://beril-dev.kbase.us) under the /ov path. This requires a little mapping through K8s and NGINX that's not built into the Rancher2 UI.
* Leave the primary beril ingress alone
* Create a new ingress for just openviking
* It needs a default mapping (http://openviking.beril.production.svc.spin.nersc.org). Save that first.
* Open it back up, go into YAML editing mode, and make sure it aligns (more or less) with `ingress-beril-openviking.yaml`. That file is set up for beril-dev, make adjustments as needed for production. Make sure the path follows the regex and pathType is `ImplementationSpecific`, Also make sure to include these two lines near the top of the file under `metadata.annotations`:
  * nginx.ingress.kubernetes.io/rewrite-target: /$2
  * nginx.ingress.kubernetes.io/use-regex: 'true'
These aren't available in the UI, so you'll have to edit directly.

Once these are deployed, OpenViking should be available by calling `https://beril.kbase.us/ov` (i.e. setting the `OPENVIKING_URL` environment variable to that endpoint and invoking one of the scripts.) Test this by making a GET request to `https://beril.kbase.us/ov/health` - you should see a similar JSON block:
```json
{
    "status": "ok",
    "healthy": true,
    "version": "0.5.10",
    "auth_mode": "api_key"
}
```

### Upgrading OpenViking
The server and the BERIL webapp's SDK move as a pair (see the comment in the root `pyproject.toml`). **Deploy the new OpenViking image first, then the webapp.** A newer server accepts the old SDK's requests; a newer SDK against an older server is refused. `GET /api/admin/context/queue` reports `store_version_ok` once the server is new enough.

Upgrading 0.4.22 → 0.5.10:
1. **Back up the workspace PVC** (`/ov/workspace`) with ingests stopped. There is no supported downgrade; restoring this backup is the rollback.
2. **Check `ov.conf` in the ConfigMap.** Since 0.5.8, a `${VAR}` that isn't set in the pod stops the server at startup. Before, the text was kept as is. Every variable it references must be in the deployment's environment.
3. Deploy the image and check `/ov/health` reports `0.5.10`. Existing accounts and user keys carry over; the workspace needs no migration. On first start the server adds a few SQLite files under `_system/` (for example the snapshot log), and an existing file-based task store stays file-based.
4. Run a non-forced reindex (`POST /api/v1/content/reindex`) to fill in the new per-file `size` field.
5. Deploy the webapp.

Things that behave differently after the upgrade:
* Search ranking changed in 0.4.23 (one global recall, no parent-score propagation), so result order and scores differ from 0.4.22.
* An admin key now sees only its own account's queue and tasks, and queue errors are summarized ("Queue processing error"). Debug a stuck ingest with the root key.
* `content/read` returns 400 for binary files (PDFs, images); empty or whitespace-only files are refused at ingest.
* A directory import where some files fail to parse now completes its task with a `partial` result rather than failing. `ingest_context.py` (and the smoke test) check each task after the queue drains: a project or doc that didn't fully land is listed at the end and marked failed in the manifest (an `!ingest-failed` entry), so `--changed` retries it, and the script exits 1. If its sources are deleted first, the next `--changed` still removes what the store holds for it. An old copy under the retired docs root is deleted only once its replacement has landed.

### Set up accounts on first deployment
There needs to be two account credentials set on the initial OpenViking deployment.

1. Set up an admin account.

An admin account needs to be created that will manage other user accounts. The configured `OV_ROOT_API_KEY` is used to create that with the following command:

```bash
curl -X POST https://beril.kbase.us/ov/api/v1/admin/accounts \
    -H "X-API-Key: ${OV_ROOT_API_KEY}" \
    -H "Content-Type: application/json" \
    -d '{"account_id": "beril", "admin_user_id": "beril_admin"}'
```

This creates a `beril` account (this is effectively the workspace or tenant which all current users will use) with the admin user named `beril_admin`. It will return results with this format:

```json
{
    "status": "ok",
    "result": {
        "account_id": "beril",
        "admin_user_id": "beril_admin",
        "isolate_user_scope_by_agent": false,
        "isolate_agent_scope_by_user": false,
        "user_key": "secret_admin_api_key",
    },
    "error": null,
    "telemetry": null
}
```

Keep that `user_key` safe! This is the admin key that will be used to create all users on behalf of the BERIL web app. Store it as `BERIL_OV_ADMIN_KEY` in the deployment secrets and redeploy.

2. Admins have global rights, including creating new users. To support having some global data inputs (i.e. controlled by the project, not users), create a new user with the following command:

```bash
curl -X POST https://beril.kbase.us/ov/api/v1/admin/accounts/beril/users \
    -H "X-API-Key: ${BERIL_OV_ADMIN_KEY}" \
    -H "Content-Type: application/json" \
    -d '{"user_id": "beril_user", "role": "user"}'
```

Which returns the following:
```json
{
    "status":"ok",
    "result":{
        "account_id":"beril",
        "user_id":"beril_user",
        "user_key":"secret_beril_user_api_key"
    },
    "error":null,
    "telemetry":null
}
```

Store that api key, too.
