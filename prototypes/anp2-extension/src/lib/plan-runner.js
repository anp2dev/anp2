const RUNNER = "plan-runner.html";
const runnerError = (code = "plan_unavailable") => Object.assign(new Error(code), { code });

// An inactive extension page keeps the Claude request running while MV3 is idle.
export async function respondInPlanRunner(input) {
  const url = chrome.runtime.getURL(RUNNER);
  const nonce = crypto.randomUUID();
  const timeoutMs = 90_000;
  const deadline = Date.now() + timeoutMs;
  let tabPromise, port, timer, onConnect;
  try {
    return await new Promise((resolve, reject) => {
      const unavailable = () => reject(runnerError());
      timer = setTimeout(unavailable, timeoutMs);
      onConnect = async (connection) => {
        if (connection.name !== nonce || connection.sender?.url?.split("#")[0] !== url) return;
        port = connection;
        port.onDisconnect.addListener(unavailable);
        port.onMessage.addListener((message) => {
          if (message.pending) return;
          if (message.error) reject(runnerError(message.error));
          else if (typeof message.value === "string") resolve(message.value);
          else unavailable();
        });
        try {
          const tab = await tabPromise;
          if (port.sender?.tab?.id !== tab.id) return unavailable();
          port.postMessage({ ...input, deadline });
        } catch { unavailable(); }
      };
      chrome.runtime.onConnect.addListener(onConnect);
      tabPromise = chrome.tabs.create({ url: `${url}#${nonce}`, active: false });
      tabPromise.catch(unavailable);
    });
  } finally {
    clearTimeout(timer);
    chrome.runtime.onConnect.removeListener(onConnect);
    port?.disconnect();
    // A timed-out create must still close the runner if Chrome opens it later.
    tabPromise?.then(({ id }) => chrome.tabs.remove(id)).catch(() => {});
  }
}
