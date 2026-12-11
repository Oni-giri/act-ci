# frontend

This folder holds the admin UI: a React app, served by Act-CI at every page URL. It replaced the
Jinja pages in ACT-50; only the login page is still made by the server. See
[DEVELOPMENT.md](DEVELOPMENT.md) to build, test and run it.

Build it and put it in the Python package (the Docker image does this for you):

```bash
npm ci && npm run build
rm -rf ../src/act_ci/static/app && cp -r dist ../src/act_ci/static/app
```

`route-map.json` is the parity map. It lists every UI route (everything except `/api/v1` and
`/mcp`) and says where it goes:

- a React page path, which keeps the URL (for example `"/runs/:runId"`);
- the `/admin/api` endpoint or endpoints that replaced a form post or live update
  (for example `"POST /admin/api/runs"`);
- `"server"`: stays a server route (login, logout, health check, static files, downloads).

`tests/test_ui_route_inventory.py` fails when a route is missing from the map, or the map names a
route the app doesn't have. When you add, change or remove a UI route, update the map in the same
change.
