# frontend

This folder will hold the React admin UI that replaces the Jinja pages (ACT-13).

`route-map.json` is the parity map. It lists every UI route the app has today (everything
except `/api/v1` and `/mcp`) and says where it goes:

- a React page path, which keeps today's URL (for example `"/runs/:runId"`);
- the planned `/admin/api` endpoint or endpoints that replace a form post or live update
  (for example `"POST /admin/api/runs"`);
- `"server"`: stays a server route (login, logout, health check, static files, downloads).

`tests/test_ui_route_inventory.py` fails when a route is missing from the map, or the map names a
route the app doesn't have. When you add, change or remove a UI route, update the map in the same
change.
