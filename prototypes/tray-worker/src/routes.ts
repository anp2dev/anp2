export const httpRoutes = [
  ["GET", "/api/limits", "limits"],
  ["POST", "/api/trays", "place"],
  ["POST", "/api/report", "reportApi"],
  ["GET", "/report/{id}", "reportPage"],
  ["POST", "/report/{id}", "reportPage"],
  ["GET", "/t/{id}", "landing"],
  ["GET", "/t/{id}/{file}", "download"],
  ["POST", "/t/{id}/{file}", "downloadForm"],
  ["GET", "/api/trays/{id}", "tray"],
  ["GET", "/api/trays/{id}/owner", "owner"],
  ["GET", "/api/trays/{id}/status", "status"],
  ["POST", "/api/trays/{id}/renew", "renew"],
  ["PUT", "/api/trays/{id}/files/{file}/chunks/{chunk}", "put"],
  ["POST", "/api/trays/{id}/files/{file}/complete", "complete"],
  ["POST", "/api/trays/{id}/receipt", "receipt"],
  ["POST", "/api/trays/{id}/decline", "decline"],
  ["POST", "/api/trays/{id}/revoke", "revoke"],
  ["POST", "/api/trays/{id}/moderate", "moderate"],
] as const;

const paths = httpRoutes.map(([method, path, name]) => ({
  method, name, pattern: new RegExp("^" + path
    .replace("{id}", "([0-9a-f]{64})").replace("{file}", "([0-9]+)").replace("{chunk}", "([0-9]+)") + "$"),
}));

export function matchRoute(method: string, path: string) {
  for (const route of paths) {
    if (route.method !== method) continue;
    const match = route.pattern.exec(path);
    if (match) return { name: route.name, id: match[1], index: Number(match[2]), chunk: Number(match[3]) };
  }
  return null;
}
