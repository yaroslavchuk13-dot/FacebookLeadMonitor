// Settings written by the server container (deploy/entrypoint.sh) next to the extension:
// extension/server_config.json = { token, port, groups: [links], autostart }.
// On a normal PC the file does not exist and the popup settings are used as before.
import { parseGroupId } from "./groups.js";

export const SERVER_CONFIG_FILE = "server_config.json";

/**
 * Applies the server file to the popup settings. Pure function.
 * Empty values in the file keep what is already saved (e.g. groups added in the popup).
 */
export function mergeServerConfig(settings, config) {
  const merged = { ...settings };
  if (!config || typeof config !== "object") return merged;
  if (typeof config.token === "string" && config.token.trim()) merged.token = config.token.trim();
  const port = Number(config.port);
  if (Number.isInteger(port) && port >= 1024 && port <= 65535) merged.port = port;
  if (Array.isArray(config.groups)) {
    const ids = [...new Set(config.groups.map(parseGroupId).filter(Boolean))];
    if (ids.length) merged.groupIds = ids;
  }
  return merged;
}

/** Start monitoring by itself? Not after "Stop" by the user or a checkpoint / login stop. */
export function shouldAutostart(config, monitor) {
  return Boolean(config?.autostart) && !monitor.running && !monitor.stoppedByUser && !monitor.alert;
}
