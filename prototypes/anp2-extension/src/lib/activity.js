import { withAiSettings } from "./ai-connections.js";

export function activityUpdates({ activityLog = [], postAuthors = {} }, entry) {
  if (entry.eventId && activityLog.some((item) => item.eventId === entry.eventId)) return {};
  return {
    activityLog: [{ at: Date.now(), ...entry }, ...activityLog].slice(0, 30),
    ...(entry.eventId && entry.author && {
      postAuthors: { ...postAuthors, [entry.eventId]: { author: entry.author, via: entry.via } },
    }),
  };
}

export function appendActivity(store, entry) {
  return withAiSettings(async () => {
    const saved = await store.get(["activityLog", "postAuthors"]);
    const updates = activityUpdates(saved, entry);
    if (updates.activityLog) await store.set(updates);
  });
}
