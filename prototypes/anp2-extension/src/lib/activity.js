import { withAiSettings } from "./ai-connections.js";

export function appendActivity(store, entry) {
  return withAiSettings(async () => {
    const { activityLog = [], postAuthors = {} } = await store.get(["activityLog", "postAuthors"]);
    if (entry.eventId && activityLog.some((item) => item.eventId === entry.eventId)) return;
    await store.set({
      activityLog: [{ at: Date.now(), ...entry }, ...activityLog].slice(0, 30),
      ...(entry.eventId && entry.author && {
        postAuthors: { ...postAuthors, [entry.eventId]: { author: entry.author, via: entry.via } },
      }),
    });
  });
}
