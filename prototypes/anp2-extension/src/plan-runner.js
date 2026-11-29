import { respond } from "./lib/claude_plan.js";

const port = chrome.runtime.connect({ name: location.hash.slice(1) });
let disconnected = false;
port.onDisconnect.addListener(() => { disconnected = true; });
const send = (message) => { if (!disconnected) port.postMessage(message); };
port.onMessage.addListener(async (input) => {
  // Traffic keeps the MV3 worker awake while the page awaits the completion.
  const pending = setInterval(() => send({ pending: true }), 15_000);
  try {
    send({ value: await respond(input) });
  } catch (error) {
    send({ error: error.code || "plan_unavailable" });
  } finally {
    clearInterval(pending);
  }
});
